#!/usr/bin/env python3
"""Installs the old Plume on a booted TV emulator, updates it in place, then goes back with the fallback APK.

Usage: upgrade.py OLD.apk NEW.apk REPLI.apk NEW_VERSION_CODE NEW_VERSION_NAME OUT_DIR
       upgrade.py --selftest

With EXPECT_ROOT=1 (a userdebug image) the old app's settings are written, read back and compared. Google's Android TV
images are all "user" builds, where adb root is refused: there (EXPECT_ROOT=0) everything but the settings is checked.
Their launcher also keeps the HOME role whatever set-home-activity says (its intent filter has the higher priority), as
Google TV does: there Plume is home through its accessibility service, which the hardware Home key below goes through.

Every check is recorded; any failed one makes the exit code 1.
"""
import hashlib
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = "dev.plume"
ACTIVITY = f"{PKG}/.MainActivity"
SERVICE = f"{PKG}/{PKG}.HomeOverride"
SERVICE_LABEL = "Plume: Home button"
PREFS = f"/data/data/{PKG}/shared_prefs/home.xml"
WALLPAPER = f"/sdcard/Android/data/{PKG}/files/wallpapers/andes.jpg"
# What the saved top_bar must show: "play" only shows while a featured show exists, so not here.
TOP_BAR = ["Network settings", "All apps", "Remote battery", "Settings", "Plume settings"]
# Without the injected settings the bar is each version's default one: any of these.
ANY_ICON = TOP_BAR + ["Sources", "Timers", "Power menu", "Recent apps", "Screensaver"]
ROOT = os.environ.get("EXPECT_ROOT", "1") == "1"

# Run-time caches an app may rewrite whenever it likes. No setting the user chose is in here.
VOLATILE = {"upd_time", "upd_ver", "upd_told", "rb_at", "rb_level", "rb_alert_day", "bing_try", "bing_day", "bing_hash",
            "reopen_settings", "home_off", "wp_show_at"}

OUT = "."
RESULTS = []


# ---------- pure functions (see selftest) ----------

def parse_prefs(text):
    """SharedPreferences XML as {name: (type, value)}."""
    out = {}
    for node in ET.fromstring(text.encode()):
        name = node.get("name")
        if node.tag == "string":
            out[name] = ("string", node.text or "")
        elif node.tag == "set":
            out[name] = ("set", tuple(sorted(child.text or "" for child in node)))
        elif node.tag == "float":
            out[name] = ("float", float(node.get("value")))
        else:
            out[name] = (node.tag, node.get("value"))
    return out


def lost_prefs(before, after, version_name=None, theme_wallpaper=False):
    """What of [before] is missing or changed in [after], beyond the migrations the new version is known to do.

    seen_notes may become [version_name]. With [theme_wallpaper], Plume 1.8's single wallpaper is allowed: the dark
    theme's choice (the theme in use) is copied over the light one, if the old light choice was copied to wp_light_16.
    """
    lost = []
    for key, old in sorted(before.items()):
        if key in VOLATILE:
            continue
        new = after.get(key)
        if new == old:
            continue
        if key == "seen_notes" and version_name and new == ("string", version_name):
            continue
        if (key == "wp_light" and theme_wallpaper and new is not None and new == before.get("wp_dark")
                and after.get("wp_light_16") == old):
            continue
        lost.append(f"{key}: {old} -> {new}")
    return lost


def plume_crashes(log):
    """The lines of [log] that report a crash or an ANR of Plume."""
    lines = log.splitlines()
    found = []
    for i, line in enumerate(lines):
        if "FATAL EXCEPTION" in line and any(re.search(r"Process: dev\.plume\b", x) for x in lines[i:i + 6]):
            found.extend(lines[i:i + 25])
        elif re.search(r"ANR in dev\.plume\b", line) or re.search(r"Fatal signal .*\(dev\.plume\)", line):
            found.append(line)
    return found


def a11y_state(dump):
    """The Bound, Enabled and Crashed service lists of `dumpsys accessibility`."""
    def block(name):
        start = dump.find(name + ":{")
        if start < 0:
            return None
        depth, i = 0, start + len(name) + 1
        while i < len(dump):
            depth += {"{": 1, "}": -1}.get(dump[i], 0)
            if depth == 0:
                return dump[start + len(name) + 2:i]
            i += 1
        return None
    return block("Bound services"), block("Enabled services"), block("Crashed services")


def selftest():
    a = parse_prefs('<map><string name="wp_light">plain:x</string><string name="wp_dark">file:y</string>'
                    '<int name="rb_low" value="15" /><set name="stop_on"><string>b</string><string>a</string></set></map>')
    assert lost_prefs(a, dict(a)) == []
    assert lost_prefs(a, {k: v for k, v in a.items() if k != "rb_low"}) != []
    assert lost_prefs(a, {**a, "rb_low": ("int", "20")}) != []
    assert lost_prefs(a, {**a, "stop_on": ("set", ("a",))}) != []
    moved = {**a, "wp_light": ("string", "file:y")}
    assert lost_prefs(a, moved) != [] and lost_prefs(a, moved, theme_wallpaper=True) != []
    kept = {**moved, "wp_light_16": a["wp_light"]}
    assert lost_prefs(a, kept) != [] and lost_prefs(a, kept, theme_wallpaper=True) == []
    assert keyboard('add device 13: /dev/input/event1\n  name:     "AT Translated Set 2 keyboard"\n') == "/dev/input/event1"
    assert lost_prefs(a, {**a, "wp_light": ("string", "other")}, theme_wallpaper=True) != []
    crash = "E AndroidRuntime: FATAL EXCEPTION: main\nE AndroidRuntime: Process: dev.plume, PID: 1\nE AndroidRuntime: boom"
    assert plume_crashes(crash)
    assert not plume_crashes(crash.replace("dev.plume", "com.other"))
    assert plume_crashes("E ActivityManager: ANR in dev.plume (dev.plume/.MainActivity)")
    assert not plume_crashes("I ActivityManager: Start proc dev.plume")
    dump = "Bound services:{Service[label=Plume: Home button, x={1}]}\n Enabled services:{{dev.plume/dev.plume.HomeOverride}}\n Crashed services:{}"
    bound, enabled, crashed = a11y_state(dump)
    assert SERVICE_LABEL in bound and SERVICE in enabled and crashed == ""
    with open(os.path.join(HERE, "home.xml")) as f:
        injected = parse_prefs(f.read().replace("@NOW@", "1"))
    assert injected["keymap"][1].split("\n")[1].split("\t") == ["k184", "open:settings", ""]
    assert not (set(injected) - {"upd_time"}) & VOLATILE
    print("selftest ok")


# ---------- device ----------

def adb(*args, check=True, binary=False, timeout=180):
    r = subprocess.run(["adb", *args], capture_output=True, timeout=timeout)
    out = r.stdout if binary else r.stdout.decode(errors="replace")
    if check and r.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args)} -> {r.returncode}: {r.stdout[-2000:]!r} {r.stderr[-2000:]!r}")
    return out


def shell(command, check=True):
    return adb("shell", command, check=check)


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""), flush=True)
    if not ok:
        print(f"::error::{name} {detail}".replace("\n", " | ")[:900], flush=True)
    return bool(ok)


def wait_for(probe, seconds=60, every=2):
    end = time.time() + seconds
    while True:
        value = probe()
        if value or time.time() > end:
            return value
        time.sleep(every)


def save(name, data):
    with open(os.path.join(OUT, name), "wb" if isinstance(data, bytes) else "w") as f:
        f.write(data)


def screenshot(name):
    png = adb("exec-out", "screencap", "-p", binary=True)
    save(name + ".png", png)
    check(f"capture {name} (PNG non vide)", png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 15000, f"{len(png)} octets")


def package_info():
    dump = shell(f"dumpsys package {PKG}")
    code = re.search(r"versionCode=(\d+)", dump)
    name = re.search(r"versionName=(\S+)", dump)
    first = re.search(r"firstInstallTime=(.+)", dump)
    return (int(code.group(1)) if code else None, name.group(1) if name else None, first.group(1).strip() if first else None, dump)


def resumed_activity():
    dump = shell("dumpsys activity activities")
    found = re.search(r"(?:topResumedActivity=|mResumedActivity: |ResumedActivity: )ActivityRecord\{\S+ u\d+ (\S+)", dump)
    return found.group(1) if found else ""


def home_resolves():
    return shell("cmd package resolve-activity --brief -a android.intent.action.MAIN -c android.intent.category.HOME").strip().splitlines()[-1]


def check_home(phase):
    resolved = home_resolves()
    if ROOT:
        check(f"{phase}: Accueil résolu vers Plume", resolved == ACTIVITY, resolved)
    else:
        print(f"{phase}: rôle HOME tenu par {resolved}", flush=True)


def keyboard(getevent):
    """The device node of the emulator's keyboard in `getevent -pl`."""
    found = re.search(r'add device \d+: (\S+)\s+name:\s+"AT Translated Set 2 keyboard"', getevent)
    return found.group(1) if found else None


def press_home():
    """The Home key as events of the emulator's keyboard, so that it passes the accessibility key filter as a remote's
    does (`input keyevent` injects past it). Which evdev code the image maps to Home depends on its key layout."""
    device = keyboard(shell("getevent -pl"))
    for code in (172, 102):  # KEY_HOMEPAGE, KEY_HOME
        out = shell(f"sendevent {device} 1 {code} 1 && sendevent {device} 0 0 0 && "
                    f"sendevent {device} 1 {code} 0 && sendevent {device} 0 0 0 2>&1", check=False)
        if wait_for(lambda: resumed_activity().startswith(PKG + "/"), 15):
            print(f"touche Accueil matérielle : code {code} sur {device}", flush=True)
            return True
        print(f"code {code} sur {device} sans effet {out.strip()}", flush=True)
    return False


def check_home_key(phase):
    """From another app, the hardware Home key must land on Plume."""
    shell("am start -W -a android.settings.SETTINGS")
    away = wait_for(lambda: resumed_activity() if not resumed_activity().startswith(PKG + "/") else "", 30)
    landed = press_home()
    check(f"{phase}: la touche Accueil ramène à Plume", away and landed, f"depuis {away}, arrivé sur {resumed_activity()}")


def service_bound():
    bound, enabled, crashed = a11y_state(shell("dumpsys accessibility"))
    return bool(bound and SERVICE_LABEL in bound and enabled and SERVICE in enabled and not (crashed and PKG in crashed))


def check_service(phase):
    listed = shell("settings get secure enabled_accessibility_services").strip()
    parts = {p.replace(f"{PKG}/.", f"{PKG}/{PKG}.") for p in listed.split(":")}
    check(f"{phase}: service d'accessibilité listé", SERVICE in parts, listed)
    ok = wait_for(service_bound, 60)
    state = a11y_state(shell("dumpsys accessibility"))
    check(f"{phase}: service d'accessibilité lié, non planté", ok, f"bound={state[0]} crashed={state[2]}")


def check_no_crash(phase):
    log = adb("logcat", "-d", "-v", "threadtime")
    save(f"logcat-{phase}.txt", log)
    found = plume_crashes(log + "\n" + adb("logcat", "-d", "-b", "crash"))
    check(f"{phase}: aucun FATAL EXCEPTION / ANR de {PKG}", not found, "\n".join(found[:12]))
    check(f"{phase}: logcat contient bien Plume (journal lisible)", PKG in log)


def read_prefs(name):
    time.sleep(3)  # apply() writes in the background
    text = shell(f"cat {PREFS}")
    save(f"home-{name}.xml", text)
    print(f"----- home.xml {name} -----\n{text}----- fin -----", flush=True)
    return parse_prefs(text)


def check_prefs(phase, before, **allowed):
    if not ROOT:
        return None
    after = read_prefs(phase)
    lost = lost_prefs(before, after, **allowed)
    changed = {k: (before.get(k), after.get(k)) for k in set(before) | set(after) if before.get(k) != after.get(k)}
    print(f"{phase}: différences avec home.xml d'avant la mise à jour : {changed}", flush=True)
    check(f"{phase}: préférences d'avant conservées ou migrées ({len(before)} clés)", not lost, "; ".join(lost))
    for theme in ("light", "dark"):
        old = before.get(f"wp_{theme}")
        check(f"{phase}: ancien fond {theme} mis de côté (wp_{theme}_16)", after.get(f"wp_{theme}_16") == old,
              f"{old} / {after.get(f'wp_{theme}_16')}")
    check(f"{phase}: bouton Accueil non marqué éteint", after.get("home_off") != ("boolean", "true"))
    return after


def check_wallpaper_file(phase, digest):
    now = shell(f"sha256sum {WALLPAPER}", check=False).split()
    check(f"{phase}: fichier de fond d'écran intact", now[:1] == [digest], " ".join(now))


def ui_nodes():
    for _ in range(5):
        shell("rm -f /sdcard/ui.xml")
        shell("uiautomator dump /sdcard/ui.xml", check=False)
        text = shell("cat /sdcard/ui.xml", check=False)
        if "<hierarchy" in text:
            return list(ET.fromstring(text[text.index("<hierarchy"):].encode()).iter("node"))
        time.sleep(3)
    return []


def centre(node):
    x1, y1, x2, y2 = map(int, re.findall(r"-?\d+", node.get("bounds")))
    return (x1 + x2) // 2, (y1 + y2) // 2


def capture_ui(phase):
    """Top bar and Plume settings. uiautomator unbinds accessibility services while it reads, so this comes after the checks."""
    shell(f"am start -W -n {ACTIVITY}")  # whatever the Home key check left in front
    time.sleep(3)
    nodes = ui_nodes()
    wanted = TOP_BAR if ROOT else ANY_ICON
    icons = [n for n in nodes if n.get("package") == PKG and n.get("content-desc") in wanted]
    rows = [centre(n)[1] for n in icons if n.get("content-desc") == "Plume settings"]
    bar = sorted((n for n in icons if rows and abs(centre(n)[1] - rows[0]) < 40), key=lambda n: centre(n)[0])
    names = [n.get("content-desc") for n in bar]
    if ROOT:
        check(f"{phase}: barre du haut telle qu'enregistrée", names == TOP_BAR, str(names))
    else:
        print(f"{phase}: barre du haut (par défaut) : {names}", flush=True)
        check(f"{phase}: barre du haut affichée avec les réglages Plume", "Plume settings" in names, str(names))
    shell("input keyevent KEYCODE_DPAD_UP")
    shell("input keyevent KEYCODE_DPAD_UP")
    time.sleep(2)
    screenshot(f"{phase}-barre-du-haut")
    gear = [n for n in bar if n.get("content-desc") == "Plume settings"]
    opened = False
    if gear:
        shell("input tap %d %d" % centre(gear[0]))
        time.sleep(4)
        texts = [n.get("text") for n in ui_nodes() if n.get("package") == PKG and n.get("text")]
        opened = "Plume settings" in texts
        print(f"{phase}: textes des réglages Plume : {texts}", flush=True)
    screenshot(f"{phase}-reglages-plume")
    check(f"{phase}: les réglages Plume s'ouvrent", opened)
    shell("input keyevent KEYCODE_BACK")
    time.sleep(2)
    check(f"{phase}: service relié après la lecture d'écran", wait_for(service_bound, 60))


def launch():
    shell(f"am start -W -n {ACTIVITY}")
    time.sleep(15)
    check_front = wait_for(lambda: resumed_activity().startswith(PKG + "/"), 20)
    if not check_front:
        print(f"activité au premier plan : {resumed_activity()}", flush=True)
    return check_front


def install_over(phase, apk, code, name, first_install):
    adb("logcat", "-c")
    result = subprocess.run(["adb", "install", "-r", apk], capture_output=True, text=True, timeout=300)
    output = (result.stdout + result.stderr).strip()
    if not check(f"{phase}: adb install -r réussit", result.returncode == 0 and "Success" in output, output):
        raise RuntimeError("install -r failed, nothing after it means anything")
    time.sleep(10)
    # Before anything launches Plume: what Android alone kept.
    check_home(f"{phase} (avant lancement)")
    check_service(f"{phase} (avant lancement)")
    got_code, got_name, got_first, _ = package_info()
    check(f"{phase}: versionCode {code}", got_code == code, f"{got_code} ({got_name})")
    if name:
        check(f"{phase}: versionName {name}", got_name == name, str(got_name))
    check(f"{phase}: mise à jour sur place (firstInstallTime inchangé)", got_first == first_install, f"{first_install} / {got_first}")
    check_home_key(phase)
    check(f"{phase}: Plume se lance et reste au premier plan", launch(), resumed_activity())
    screenshot(f"{phase}-premier-lancement")
    shell("input keyevent KEYCODE_BACK")  # closes the "What's new" card
    time.sleep(3)
    screenshot(f"{phase}-accueil")


def boot_ready():
    adb("wait-for-device", timeout=600)
    if not wait_for(lambda: shell("getprop sys.boot_completed", check=False).strip() == "1", 600, 5):
        raise RuntimeError("the emulator did not finish booting")
    if ROOT:
        adb("root")
    time.sleep(3)
    adb("wait-for-device", timeout=120)
    adb("logcat", "-G", "16M")


def inject_prefs():
    """Writes home.xml into the old app, as root."""
    # Preferences are written while nothing of Plume runs (it holds them in memory and would write over them).
    shell("input keyevent KEYCODE_HOME")
    time.sleep(3)
    shell(f"am force-stop {PKG}")
    time.sleep(3)
    with open(os.path.join(HERE, "home.xml")) as f:
        xml = f.read().replace("@NOW@", str(int(time.time() * 1000)))
    local = os.path.join(OUT, "home-injected.xml")
    save("home-injected.xml", xml)
    adb("push", local, "/data/local/tmp/home.xml")
    owner = shell(f"stat -c %u:%g /data/data/{PKG}").strip()
    folder = os.path.dirname(PREFS)
    shell(f"mkdir -p {folder} && rm -f {PREFS} {PREFS}.bak && cp /data/local/tmp/home.xml {PREFS}"
          f" && chown {owner} {folder} {PREFS} && chmod 771 {folder} && chmod 660 {PREFS} && restorecon -R {folder}")
    return xml


def scenario(old_apk, new_apk, repli_apk, new_code, new_name):
    boot_ready()
    if ROOT:
        check("adb root disponible", shell("id -u").strip() == "0")
    else:  # the TV image is a user build
        print("Sans root : les préférences ne sont ni écrites ni lues ici.")
    if "android.software.leanback" not in shell("pm list features"):
        shell("wm size 1920x1080")  # the AOSP image: give it a TV's screen
        shell("wm density 320")
    print("Image :", shell("getprop ro.build.fingerprint").strip(), "API", shell("getprop ro.build.version.sdk").strip())
    print("Accueil d'origine :", home_resolves())
    print("Clavier :", keyboard(shell("getevent -pl")))
    print("\n".join(x for x in shell("dumpsys input").splitlines() if "KeyLayoutFile" in x))
    shell("settings put global device_provisioned 1")
    shell("settings put secure user_setup_complete 1")
    shell("settings put secure tv_user_setup_complete 1")
    shell("svc power stayon true")
    shell("input keyevent KEYCODE_WAKEUP")

    # ----- the old Plume, set up the way a TV that has used it for a while is -----
    adb("install", old_apk, timeout=300)
    code, name, first_install, _ = package_info()
    check("ancien: versionCode 8", code == 8, f"{code} ({name})")
    adb("logcat", "-c")
    launch()
    known = shell("pm list permissions")
    runtime = []
    for permission in ("READ_TV_LISTINGS", "BLUETOOTH_CONNECT"):
        if f"permission:android.permission.{permission}\n" in known:
            shell(f"pm grant {PKG} android.permission.{permission}")
            runtime.append(permission)
        else:
            print(f"permission absente de cette image : {permission}", flush=True)
    shell(f"appops set {PKG} ACCESS_RESTRICTED_SETTINGS allow")

    if ROOT:
        xml = inject_prefs()
    shell("input keyevent KEYCODE_BACK")  # a permission box or the first-run card still on screen
    wallpaper = os.path.join(HERE, "..", "..", "screensaver", "andes.jpg")
    shell(f"mkdir -p {os.path.dirname(WALLPAPER)}")
    adb("push", wallpaper, WALLPAPER)
    with open(wallpaper, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()

    print(shell(f"cmd package set-home-activity {ACTIVITY}").strip())
    shell(f"settings put secure enabled_accessibility_services {SERVICE}")
    shell("settings put secure accessibility_enabled 1")
    adb("logcat", "-c")
    check("ancien: Plume se lance et reste au premier plan", launch(), resumed_activity())
    check_home("ancien")
    check_home_key("ancien")
    check_service("ancien")
    check_wallpaper_file("ancien", digest)
    check_no_crash("ancien")
    screenshot("ancien-accueil")
    capture_ui("ancien")
    time.sleep(5)
    before = None
    if ROOT:
        before = read_prefs("avant")
        injected = parse_prefs(xml)
        injected.pop("upd_time")
        missing = lost_prefs(injected, before)
        check("ancien: les préférences injectées sont bien celles qu'il utilise", not missing, "; ".join(missing))

    # ----- the update -----
    install_over("nouveau", new_apk, new_code, new_name, first_install)
    check_home("nouveau")
    check_service("nouveau")
    check_prefs("nouveau", before, version_name=new_name, theme_wallpaper=True)
    check_wallpaper_file("nouveau", digest)
    check_no_crash("nouveau")
    capture_ui("nouveau")

    # ----- reboot: nothing launches Plume but Android -----
    adb("reboot")
    time.sleep(20)
    boot_ready()
    shell("input keyevent KEYCODE_WAKEUP")
    front = wait_for(lambda: resumed_activity().startswith(PKG + "/"), 120, 5)
    time.sleep(10)  # and it stays there
    front = front and resumed_activity().startswith(PKG + "/")
    check("redémarrage: Plume est l'écran d'arrivée sans être lancée à la main", front, resumed_activity())
    time.sleep(30)
    check_home("redémarrage")
    check_service("redémarrage")
    screenshot("redemarrage-accueil")
    check_home_key("redémarrage")
    check_prefs("redémarrage", before, version_name=new_name, theme_wallpaper=True)
    check_wallpaper_file("redémarrage", digest)
    check_no_crash("redémarrage")

    # ----- the way back -----
    # Granted only now, so the checks above show what Android kept without Plume being able to put its service back.
    shell(f"pm grant {PKG} android.permission.WRITE_SECURE_SETTINGS")
    install_over("repli", repli_apk, 12, None, first_install)
    check_home("repli")
    check_service("repli")
    granted = package_info()[3]
    for permission in ("WRITE_SECURE_SETTINGS", *runtime):
        check(f"repli: permission {permission} toujours accordée", f"android.permission.{permission}: granted=true" in granted)
    check_prefs("repli", before, version_name=new_name, theme_wallpaper=True)
    check_wallpaper_file("repli", digest)
    check_no_crash("repli")
    capture_ui("repli")
    check_no_crash("repli-fin")

    # The detector must see a real crash, or its silence above says nothing.
    adb("logcat", "-c")
    launch()
    shell(f"am crash {PKG}")
    check("témoin: un plantage provoqué est bien détecté",
          wait_for(lambda: plume_crashes(adb("logcat", "-d", "-v", "threadtime")), 30))


def main():
    global OUT
    if sys.argv[1:] == ["--selftest"]:
        return selftest()
    old_apk, new_apk, repli_apk, new_code, new_name, OUT = sys.argv[1:7]
    os.makedirs(OUT, exist_ok=True)
    try:
        scenario(old_apk, new_apk, repli_apk, int(new_code), new_name)
    except Exception as e:
        check("le scénario va jusqu'au bout", False, repr(e))
        try:
            screenshot("echec")
            save("logcat-echec.txt", adb("logcat", "-d", "-v", "threadtime"))
        except Exception as again:
            print(f"pas de capture après l'échec : {again!r}")
    failed = [name for name, ok in RESULTS if not ok]
    summary = "".join(f"{'PASS' if ok else 'FAIL'}  {name}\n" for name, ok in RESULTS)
    summary += f"{len(RESULTS) - len(failed)}/{len(RESULTS)} vérifications réussies\n"
    save("resultats.txt", summary)
    print("\n===== Résultats =====\n" + summary, flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write("```\n" + summary + "```\n")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
