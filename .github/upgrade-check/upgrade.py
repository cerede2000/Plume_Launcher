#!/usr/bin/env python3
"""Installs the old Plume on a booted TV emulator, updates it in place, then goes back with the fallback APK.

Usage: upgrade.py OLD.apk NEW.apk REPLI.apk NEW_VERSION_CODE NEW_VERSION_NAME OUT_DIR
       upgrade.py --selftest

With EXPECT_ROOT=1 (a userdebug image) the old app's settings are written, read back and compared. Google's Android TV
images are all "user" builds, where adb root is refused: there (EXPECT_ROOT=0) everything but the settings is checked.
Their launcher also keeps the HOME role whatever set-home-activity says (its intent filter has the higher priority), as
Google TV does: there Plume is home through its accessibility service, which the Home key of a virtual keyboard goes
through.

VARIANT=rockies or VARIANT=sans-fond (root only) is a short run for the wallpaper: an old Plume still on the built-in
Rockies pictures, or with none chosen, must show the Bing picture after the update, never a plain colour.

Every check is recorded; any failed one makes the exit code 1.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
import zlib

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
VARIANT = os.environ.get("VARIANT", "complet")
BADGE = (0xFF, 0x45, 0x3A)  # the red dot on the Plume settings icon (MainActivity.BADGE)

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


def png_rows(png, until):
    """(bytes per pixel, rows 0..until-1) of an 8-bit RGB or RGBA screenshot."""
    width = int.from_bytes(png[16:20], "big")
    assert png[24] == 8 and png[25] in (2, 6), "unexpected PNG format"
    bpp = 4 if png[25] == 6 else 3
    data, at = b"", 8
    while at < len(png):
        length = int.from_bytes(png[at:at + 4], "big")
        if png[at + 4:at + 8] == b"IDAT":
            data += png[at + 8:at + 8 + length]
        at += 12 + length
    raw, stride = zlib.decompress(data), width * bpp
    rows, previous = [], bytearray(stride)
    for y in range(min(until, int.from_bytes(png[20:24], "big"))):
        kind = raw[y * (stride + 1)]
        line = bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        if kind:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = previous[i]
                if kind == 1:
                    add = a
                elif kind == 2:
                    add = b
                elif kind == 3:
                    add = (a + b) // 2
                else:
                    c = previous[i - bpp] if i >= bpp else 0
                    pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                    add = a if pa <= pb and pa <= pc else b if pb <= pc else c
                line[i] = (line[i] + add) & 0xFF
        rows.append(line)
        previous = line
    return bpp, rows


def pixels(png, box):
    x1, y1, x2, y2 = box
    bpp, rows = png_rows(png, y2)
    return [tuple(row[x * bpp:x * bpp + 3]) for row in rows[y1:y2] for x in range(x1, x2)]


def badge_pixels(png, box):
    return sum(1 for p in pixels(png, box) if all(abs(v - w) <= 12 for v, w in zip(p, BADGE)))


def dominant_share(png, box):
    """The part of [box] that its most frequent colour takes: near 1 on a plain wallpaper."""
    found = pixels(png, box)
    counts = {}
    for p in found:
        counts[p] = counts.get(p, 0) + 1
    return max(counts.values()) / len(found)


def variant_xml(xml, variant):
    """home.xml with the old app on its built-in Rockies pictures, or with no wallpaper chosen."""
    xml = re.sub(r'\s*<string name="wp_(dark|light)">[^<]*</string>', "", xml)
    if variant == "rockies":
        xml = xml.replace("</map>", '    <string name="wp_light">res:Rockies (day)</string>\n'
                          '    <string name="wp_dark">res:Rockies (dusk)</string>\n</map>')
    return xml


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
    def chunk(kind, body):
        return len(body).to_bytes(4, "big") + kind + body + zlib.crc32(kind + body).to_bytes(4, "big")
    # 4x5 RGB, one row per PNG filter, every pixel (10, 20, 30) except a badge-red one at (3, 4)
    want = [[(10, 20, 30)] * 4 for _ in range(5)]
    want[4][3] = BADGE
    raw, previous = b"", [0] * 12
    for kind, row in enumerate(want):
        line = [v for p in row for v in p]
        out = []
        for i, v in enumerate(line):
            a, b, c = (line[i - 3] if i >= 3 else 0), previous[i], (previous[i - 3] if i >= 3 else 0)
            pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
            paeth = a if pa <= pb and pa <= pc else b if pb <= pc else c
            out.append((v - (0, a, b, (a + b) // 2, paeth)[kind]) & 0xFF)
        raw += bytes([kind, *out])
        previous = line
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", (4).to_bytes(4, "big") + (5).to_bytes(4, "big") + bytes([8, 2, 0, 0, 0]))
           + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    assert pixels(png, (0, 0, 4, 5)) == [p for row in want for p in row]
    assert badge_pixels(png, (0, 0, 4, 5)) == 1 and dominant_share(png, (0, 0, 4, 5)) == 0.95
    keys = [json.loads(line) for line in uinput_home().splitlines()]
    assert [k["command"] for k in keys] == ["register", "delay", "inject", "delay", "inject", "delay"]
    assert keys[2]["events"] == [1, 172, 1, 0, 0, 0] and keys[4]["events"] == [1, 172, 0, 0, 0, 0]
    with open(os.path.join(HERE, "home.xml")) as f:
        injected = parse_prefs(f.read().replace("@NOW@", "1"))
    assert injected["keymap"][1].split("\n")[1].split("\t") == ["k184", "open:settings", ""]
    assert set(injected) & VOLATILE == {"upd_time", "upd_ver", "upd_told"}
    with open(os.path.join(HERE, "home.xml")) as f:
        text = f.read().replace("@NOW@", "1")
    rockies, none = parse_prefs(variant_xml(text, "rockies")), parse_prefs(variant_xml(text, "sans-fond"))
    assert rockies["wp_light"][1] == "res:Rockies (day)" and rockies["wp_dark"][1] == "res:Rockies (dusk)"
    assert "wp_light" not in none and "wp_dark" not in none and none["theme"] == injected["theme"]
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


def uinput_home():
    """The commands of a virtual keyboard (evdev 172, KEY_HOMEPAGE: Home in Generic.kl) that presses Home once."""
    def command(verb, **more):
        return json.dumps({"id": 1, "command": verb, **more})
    return "\n".join([
        command("register", name="Upgrade check keyboard", vid=6353, pid=11330, bus="usb",
                configuration=[{"type": 100, "data": [1]}, {"type": 101, "data": [172]}]),
        command("delay", duration=2000),
        command("inject", events=[1, 172, 1, 0, 0, 0]),
        command("delay", duration=60),
        command("inject", events=[1, 172, 0, 0, 0, 0]),
        command("delay", duration=1500),
    ]) + "\n"


def press_home():
    """Home through InputReader, so that it passes the accessibility key filter as a remote's does (`input keyevent`
    injects past it, and a user build refuses sendevent)."""
    r = subprocess.run(["adb", "shell", "uinput", "-"], input=uinput_home(), capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or r.stdout.strip() or r.stderr.strip():
        print(f"uinput : {r.returncode} {r.stdout} {r.stderr}", flush=True)


def cover_up():
    """Memory's cover, which swallows keys and brings Plume back by itself when it is done."""
    windows = re.split(r"\n  Window #\d+ ", shell("dumpsys window windows"))
    return any(PKG in w.split("\n")[0] and "ACCESSIBILITY_OVERLAY" in w for w in windows)


def other_app_in_front(seconds=10):
    """Opens Settings and waits until it stays: nothing but the key may then bring Plume back."""
    for _ in range(3):
        wait_for(lambda: not cover_up(), 90)
        shell("am start -W -a android.settings.SETTINGS")
        end, stayed = time.time() + seconds, True
        while stayed and time.time() < end:
            time.sleep(2)
            stayed = not resumed_activity().startswith(PKG + "/") and not cover_up()
        if stayed:
            return resumed_activity()
    return ""


def check_home_key(phase):
    """From another app, the keyboard's Home key must land on Plume."""
    away = other_app_in_front()
    press_home()
    landed = wait_for(lambda: resumed_activity().startswith(PKG + "/"), 20)
    check(f"{phase}: la touche Accueil ramène à Plume", away and landed, f"depuis {away or '?'}, arrivé sur {resumed_activity()}")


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


def top_bar():
    wanted = TOP_BAR if ROOT else ANY_ICON
    nodes = ui_nodes()
    icons = [n for n in nodes if n.get("package") == PKG and n.get("content-desc") in wanted]
    rows = [centre(n)[1] for n in icons if n.get("content-desc") == "Plume settings"]
    bar = sorted((n for n in icons if rows and abs(centre(n)[1] - rows[0]) < 40), key=lambda n: centre(n)[0])
    return bar, [n.get("text") for n in nodes if n.get("text")]


def capture_ui(phase, badge=None):
    """Top bar and Plume settings. uiautomator unbinds accessibility services while it reads, so this comes after the
    checks. [badge]: whether the red dot must be on the Plume settings icon (None: not looked at)."""
    shell(f"am start -W -n {ACTIVITY}")  # whatever the Home key check left in front
    time.sleep(3)
    for _ in range(4):
        bar, texts = top_bar()
        if bar:
            break
        print(f"{phase}: une carte couvre la barre, fermée par Retour : {texts}", flush=True)
        screenshot(f"{phase}-carte")
        shell("input keyevent KEYCODE_BACK")
        time.sleep(3)
    names = [n.get("content-desc") for n in bar]
    if ROOT:
        check(f"{phase}: barre du haut telle qu'enregistrée", names == TOP_BAR, str(names))
    else:
        print(f"{phase}: barre du haut (par défaut) : {names}", flush=True)
        check(f"{phase}: barre du haut affichée avec les réglages Plume", "Plume settings" in names, str(names))
    gear = [n for n in bar if n.get("content-desc") == "Plume settings"]
    if badge is not None and gear:
        time.sleep(2)
        box = tuple(map(int, re.findall(r"\d+", gear[0].get("bounds"))))
        red = badge_pixels(adb("exec-out", "screencap", "-p", binary=True), box)
        check(f"{phase}: pastille {'présente (témoin)' if badge else 'absente'} sur les réglages Plume",
              red > 60 if badge else red < 10, f"{red} pixels rouges")
    shell("input keyevent KEYCODE_DPAD_UP")
    shell("input keyevent KEYCODE_DPAD_UP")
    time.sleep(2)
    screenshot(f"{phase}-barre-du-haut")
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


def grant_runtime():
    granted = []
    for permission in ("READ_TV_LISTINGS", "BLUETOOTH_CONNECT"):
        out = shell(f"pm grant {PKG} android.permission.{permission} 2>&1", check=False)
        if not out.strip():
            granted.append(permission)
        elif "Unknown permission" in out:
            print(f"permission absente de cette image : {permission}", flush=True)
        else:
            check(f"permission {permission} accordée", False, out[:400])
    return granted


def check_update_search(phase, after):
    """The new Plume looks for releases of the fork, which has none: nothing to offer and no failure."""
    check(f"{phase}: recherche de mise à jour faite sans échec (aucune version trouvée)",
          after.get("upd_ver") == ("string", "") and "upd_time" in after, f"upd_ver={after.get('upd_ver')}")
    log = adb("logcat", "-d", "-v", "threadtime")
    check(f"{phase}: aucun message d'échec de recherche au journal", "update check failed" not in log)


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
    if VARIANT != "complet":
        xml = variant_xml(xml, VARIANT)
    local = os.path.join(OUT, "home-injected.xml")
    save("home-injected.xml", xml)
    adb("push", local, "/data/local/tmp/home.xml")
    owner = shell(f"stat -c %u:%g /data/data/{PKG}").strip()
    folder = os.path.dirname(PREFS)
    shell(f"mkdir -p {folder} && rm -f {PREFS} {PREFS}.bak && cp /data/local/tmp/home.xml {PREFS}"
          f" && chown {owner} {folder} {PREFS} && chmod 771 {folder} && chmod 660 {PREFS} && restorecon -R {folder}")
    return xml


def prepare():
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
    shell("settings put global device_provisioned 1")
    shell("settings put secure user_setup_complete 1")
    shell("settings put secure tv_user_setup_complete 1")
    shell("svc power stayon true")
    shell("input keyevent KEYCODE_WAKEUP")


def wallpaper_scenario(old_apk, new_apk, new_code):
    """The short run of VARIANT: from the built-in pictures (or none) to the Bing one."""
    prepare()
    adb("install", old_apk, timeout=300)
    launch()
    grant_runtime()
    xml = inject_prefs()
    print(shell(f"cmd package set-home-activity {ACTIVITY}").strip())
    shell(f"settings put secure enabled_accessibility_services {SERVICE}")
    shell("settings put secure accessibility_enabled 1")
    check(f"{VARIANT} ancien: Plume se lance", launch(), resumed_activity())
    screenshot(f"{VARIANT}-ancien")
    before = read_prefs(f"{VARIANT}-avant")
    old = {k: before.get(k) for k in ("wp_light", "wp_dark")}
    injected = parse_prefs(xml)
    check(f"{VARIANT} ancien: fonds de départ en place", old == {k: injected.get(k) for k in old}, str(old))
    adb("logcat", "-c")
    result = adb("install", "-r", new_apk, timeout=300)
    check(f"{VARIANT}: adb install -r réussit", "Success" in result, result)
    check(f"{VARIANT}: versionCode {new_code}", package_info()[0] == new_code)
    time.sleep(10)
    check(f"{VARIANT}: Plume se lance après la mise à jour", launch(), resumed_activity())
    for _ in range(4):  # the What's new card and Cue's
        if top_bar()[0]:
            break
        shell("input keyevent KEYCODE_BACK")
        time.sleep(3)
    wait_for(lambda: "bing_day" in shell(f"cat {PREFS}"), 90, 5)
    time.sleep(8)
    after = read_prefs(f"{VARIANT}-apres")
    for theme in ("light", "dark"):
        check(f"{VARIANT}: wp_{theme} devient Bing", after.get(f"wp_{theme}") == ("string", "bing"), str(after.get(f"wp_{theme}")))
        check(f"{VARIANT}: ancien wp_{theme} mis de côté", after.get(f"wp_{theme}_16") == old[f"wp_{theme}"],
              f"{old[f'wp_{theme}']} / {after.get(f'wp_{theme}_16')}")
    check(f"{VARIANT}: image Bing téléchargée", "bing_day" in after and "bing_hash" in after)
    png = adb("exec-out", "screencap", "-p", binary=True)
    save(f"{VARIANT}-nouveau.png", png)
    share = dominant_share(png, (200, 300, 1700, 700))
    check(f"{VARIANT}: le fond affiché n'est pas un aplat", share < 0.4, f"couleur la plus fréquente : {share:.0%}")
    check_update_search(VARIANT, after)
    check_no_crash(VARIANT)


def scenario(old_apk, new_apk, repli_apk, new_code, new_name):
    prepare()

    # ----- the old Plume, set up the way a TV that has used it for a while is -----
    adb("install", old_apk, timeout=300)
    code, name, first_install, _ = package_info()
    check("ancien: versionCode 8", code == 8, f"{code} ({name})")
    adb("logcat", "-c")
    launch()
    runtime = grant_runtime()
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
    capture_ui("ancien", badge=True if ROOT else None)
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
    after = check_prefs("nouveau", before, version_name=new_name, theme_wallpaper=True)
    if ROOT:
        check_update_search("nouveau", after)
    check_wallpaper_file("nouveau", digest)
    check_no_crash("nouveau")
    capture_ui("nouveau", badge=False)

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
    capture_ui("repli", badge=False)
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
        if VARIANT == "complet":
            scenario(old_apk, new_apk, repli_apk, int(new_code), new_name)
        else:
            wallpaper_scenario(old_apk, new_apk, int(new_code))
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
