#!/usr/bin/env python3
"""Installs the old Plume (1.7.1, what the TV runs) on a booted TV emulator in French, with the TV's permissions, updates
it in place, then goes back with the fallback APK.

Usage: upgrade.py OLD.apk NEW.apk REPLI.apk NEW_VERSION_CODE NEW_VERSION_NAME OUT_DIR
       upgrade.py --row-apps DIR     builds the stand-ins for the apps of the TV's row (needs ANDROID_HOME and a JDK)
       upgrade.py --selftest

ROW_APPS is the folder --row-apps filled. With EXPECT_ROOT=1 (a userdebug image) the old app's settings are written, as
the TV has them where its screen shows them, then read back and compared. Google's Android TV images are all "user"
builds, where adb root is refused: there (EXPECT_ROOT=0) everything but the settings is checked. Their launcher also
keeps the HOME role whatever set-home-activity says (its intent filter has the higher priority), as Google TV does:
there Plume is home through its accessibility service, which the Home key of a virtual keyboard goes through.

Every check is recorded; any failed one makes the exit code 1.
"""
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = "dev.plume"
ACTIVITY = f"{PKG}/.MainActivity"
SERVICE = f"{PKG}/{PKG}.HomeOverride"
SERVICE_LABEL = "Plume : bouton Accueil"  # the emulator runs in French, as the TV
PREFS = f"/data/data/{PKG}/shared_prefs/home.xml"
FILES = f"/data/data/{PKG}/files"
WALLPAPER = f"/sdcard/Android/data/{PKG}/files/wallpapers/andes.jpg"
GEAR = "Paramètres de Plume"
BATTERY = "Pile de la télécommande"
# The TV's top bar, left to right (top_bar in home.xml). Nothing else may be on it.
TOP_BAR = ["Toutes les applis", "Paramètres réseau", GEAR, BATTERY, "Menu d'alimentation"]
PIN = "1234"  # lock_pin in home.xml
PIN_TITLE = "Saisissez le code PIN"
FEATURED = "À l'affiche : Runner"  # wp_show_title in home.xml
# Stand-ins for the five apps of the TV's row, in its order (the n_ counts of home.xml).
ROW = [("essai.rangee.freetv", "Free TV"), ("essai.rangee.wholphin", "Wholphin"), ("essai.rangee.smart", "SmartTube"),
       ("essai.rangee.vradio", "VRadio"), ("essai.rangee.lecteur", "Lecteur")]
# The two settings entries 1.8 adds to its apps list: they start out of the row.
SETTINGS_TILES = ("settings:plume", "settings:android")
ROOT = os.environ.get("EXPECT_ROOT", "1") == "1"
BADGE = (0xFF, 0x45, 0x3A)  # the red dot on the Plume settings icon (MainActivity.BADGE)

# Run-time caches an app may rewrite whenever it likes. No setting the user chose is in here.
# glass_hue is the mean colour of the picture on screen, wx_*/geo_time the last weather reading, futurity_* what the
# Home service remembers while it is bound. upd_ver and upd_time are checked on their own (check_update_search).
VOLATILE = {"upd_time", "upd_ver", "upd_told", "rb_at", "rb_level", "rb_alert_day", "bing_try", "bing_day", "bing_hash",
            "reopen_settings", "home_off", "wp_show_at", "glass_hue", "wx_time", "wx_temp", "wx_code", "wx_day",
            "geo_time", "futurity_set", "futurity_was"}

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


def lost_prefs(before, after, version_name=None, extras=None):
    """What of [before] is missing or changed in [after], beyond the migrations the new version is known to do.

    seen_notes may become [version_name]. With [extras] (the image's phone apps, which 1.8 takes out of the row on its
    own), row_hidden may become exactly: what it was, without them, plus the two settings entries 1.8 adds.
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
        if (key == "row_hidden" and extras is not None
                and new == ("set", tuple(sorted((set(old[1]) - set(extras)) | set(SETTINGS_TILES))))):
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


def injected_xml(template, now, hidden):
    """home.xml with the current time and the apps to hide."""
    lines = "".join(f"<string>{pkg}</string>" for pkg in sorted(hidden))
    return template.replace("@NOW@", str(now)).replace("<string>@HIDDEN@</string>", lines)


def launcher_packages(output):
    """The packages in the output of `cmd package query-activities --brief`."""
    return {line.strip().split("/")[0] for line in output.splitlines() if re.fullmatch(r"\s*[\w.]+/\S+", line)}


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
    h = {"row_hidden": ("set", ("a.phone", "b.tv"))}
    moved = {"row_hidden": ("set", ("b.tv", *sorted(SETTINGS_TILES)))}
    assert lost_prefs(h, moved) != [] and lost_prefs(h, moved, extras={"a.phone"}) == []
    assert lost_prefs(h, moved, extras=set()) != []
    assert lost_prefs(h, {"row_hidden": ("set", tuple(sorted(SETTINGS_TILES)))}, extras={"a.phone"}) != []
    assert launcher_packages("priority=0 isDefault=false\n  a.b/.Main\n  c.d/c.d.Main\n2 activities found:\n") == {"a.b", "c.d"}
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
        template = f.read()
    injected = parse_prefs(injected_xml(template, 1, ["z.app", "y.app"]))
    assert injected["row_hidden"] == ("set", ("com.example.masquee", "y.app", "z.app"))
    assert parse_prefs(injected_xml(template, 1, []))["row_hidden"] == ("set", ("com.example.masquee",))
    assert injected["keymap"][1].split("\n")[1].split("\t") == ["k184", "open:settings", ""]
    assert set(injected) & VOLATILE == {"upd_time", "upd_ver", "upd_told", "rb_at", "rb_level", "wp_show_at"}
    salt, digest = injected["lock_pin"][1].split(":")
    assert hashlib.sha256((salt + PIN).encode()).hexdigest() == digest
    assert injected["top_bar"] == ("string", "apps,wifi,plume,battery,power")
    assert [k for k, _ in sorted(((p, int(injected["n_" + p][1])) for p, _ in ROW), key=lambda x: -x[1])] == [p for p, _ in ROW]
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


def check_shows_file(phase, name, digest):
    """The Shows picture on disk: 1.7.1 keeps it as shows.jpg, 1.8 renames a 1920x1080 one to shows-hd.jpg."""
    if not ROOT:
        return
    listing = shell(f"cd {FILES} && sha256sum shows*.jpg", check=False)
    found = {parts[1]: parts[0] for parts in (line.split() for line in listing.splitlines()) if len(parts) == 2}
    check(f"{phase}: image Séries conservée sous {name}", found == {name: digest}, listing.strip())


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


def home_screen():
    """(top bar icons left to right, every text of Plume, the app row's names or None) from one screen dump. The top bar
    is every described child of the bar that holds the Plume settings icon, so an icon added by anyone shows."""
    nodes = ui_nodes()
    parents = {child: node for node in nodes for child in node}
    gear = [n for n in nodes if n.get("package") == PKG and n.get("content-desc") == GEAR]
    bar = []
    if gear and gear[0] in parents:
        bar = sorted((n for n in parents[gear[0]] if n.get("content-desc")), key=lambda n: centre(n)[0])
    rows = [n for n in nodes if n.get("resource-id") == f"{PKG}:id/appRow"]
    row = [c.get("content-desc") for c in rows[0] if c.get("content-desc")] if rows else None
    texts = [n.get("text") for n in nodes if n.get("package") == PKG and n.get("text")]
    return bar, texts, row


def icon_names(bar):
    """The names on the top bar; the battery's without its level."""
    return [BATTERY if n.get("content-desc").startswith(BATTERY) else n.get("content-desc") for n in bar]


def focus_gear():
    """Moves the focus along the top bar to the Plume settings icon. Returns what had it last."""
    focus = []
    for _ in range(10):
        nodes = ui_nodes()
        focus = [n for n in nodes if n.get("focused") == "true"]
        gear = [n for n in nodes if n.get("package") == PKG and n.get("content-desc") == GEAR]
        if not gear or (focus and focus[0].get("content-desc") == GEAR):
            break
        right = not focus or centre(focus[0])[0] < centre(gear[0])[0]
        shell("input keyevent KEYCODE_DPAD_" + ("RIGHT" if right else "LEFT"))
        time.sleep(1)
    return [n.get("content-desc") for n in focus]


def open_settings(phase):
    """With the remote only (a tap would leave the PIN boxes without focus): along the bar to the gear, then OK."""
    focus = focus_gear()
    if not check(f"{phase}: les réglages Plume atteints à la télécommande", focus == [GEAR], str(focus)):
        return
    shell("input keyevent KEYCODE_DPAD_CENTER")
    time.sleep(4)
    texts = home_screen()[1]
    asked = PIN_TITLE in texts
    if ROOT:
        check(f"{phase}: le code PIN est demandé", asked, str(texts))
    if asked:
        screenshot(f"{phase}-code-pin")
        for digit in PIN:
            shell(f"input keyevent KEYCODE_{digit}")
        time.sleep(4)
        texts = home_screen()[1]
    print(f"{phase}: textes des réglages Plume : {texts}", flush=True)
    screenshot(f"{phase}-reglages-plume")
    check(f"{phase}: les réglages Plume s'ouvrent", GEAR in texts and PIN_TITLE not in texts, str(texts))


def capture_ui(phase, badge=None, row=None):
    """Top bar, app row, Shows wallpaper and Plume settings. uiautomator unbinds accessibility services while it reads,
    so this comes after the checks. [badge]: whether the red dot must be on the Plume settings icon (None: not looked
    at). [row]: the app row the old Plume showed. Returns the app row read."""
    shell(f"am start -W -n {ACTIVITY}")  # whatever the Home key check left in front
    time.sleep(5)
    for _ in range(4):
        bar, texts, now = home_screen()
        if bar:
            break
        print(f"{phase}: une carte couvre la barre, fermée par Retour : {texts}", flush=True)
        screenshot(f"{phase}-carte")
        shell("input keyevent KEYCODE_BACK")
        time.sleep(3)
    names = icon_names(bar)
    print(f"{phase}: barre du haut : {[n.get('content-desc') for n in bar]}", flush=True)
    print(f"{phase}: rangée d'applis : {now}", flush=True)
    print(f"{phase}: textes de l'accueil : {texts}", flush=True)
    if ROOT:
        check(f"{phase}: barre du haut identique à celle de la télé (5 icônes, cet ordre)", names == TOP_BAR, str(names))
    else:
        check(f"{phase}: barre du haut affichée avec les réglages Plume", GEAR in names, str(names))
    if row is None:
        wanted = [label for _, label in ROW]
        check(f"{phase}: rangée d'applis lue" + (" (les cinq applis, dans l'ordre)" if ROOT else ""),
              now == wanted if ROOT else bool(now), str(now))
    else:
        check(f"{phase}: rangée d'applis identique à celle d'avant la mise à jour", now == row, f"avant {row} / {now}")
    gear = [n for n in bar if n.get("content-desc") == GEAR]
    if badge is not None and gear:
        time.sleep(2)
        box = tuple(map(int, re.findall(r"\d+", gear[0].get("bounds"))))
        red = badge_pixels(adb("exec-out", "screencap", "-p", binary=True), box)
        check(f"{phase}: pastille {'présente' if badge else 'absente'} sur les réglages Plume",
              red > 60 if badge else red < 10, f"{red} pixels rouges")
    shell("input keyevent KEYCODE_DPAD_UP")
    shell("input keyevent KEYCODE_DPAD_UP")
    time.sleep(3)
    screenshot(f"{phase}-barre-du-haut")
    if ROOT:
        share = dominant_share(adb("exec-out", "screencap", "-p", binary=True), (200, 300, 1700, 700))
        files = shell(f"ls -l {FILES}", check=False).strip()
        check(f"{phase}: fond Séries affiché avec « {FEATURED} »", FEATURED in texts and share < 0.4,
              f"titre {'présent' if FEATURED in texts else 'absent'}, couleur la plus fréquente {share:.0%}, fichiers : {files}")
    if gear:
        open_settings(phase)
        shell("input keyevent KEYCODE_BACK")
        time.sleep(2)
    else:
        check(f"{phase}: les réglages Plume s'ouvrent", False, "icône absente")
    check(f"{phase}: service relié après la lecture d'écran", wait_for(service_bound, 60))
    return now


def check_state(phase, granted):
    """The permissions, app-ops, accessibility settings and language the TV had before the update."""
    dump = package_info()[3]
    for permission in granted:
        check(f"{phase}: autorisation {permission} accordée", f"android.permission.{permission}: granted=true" in dump)
    photos = re.findall(r"android\.permission\.READ_MEDIA_IMAGES: granted=(\w+)", dump)
    check(f"{phase}: autorisation READ_MEDIA_IMAGES refusée", photos and set(photos) == {"false"}, str(photos))
    ops = shell(f"appops get {PKG}")
    for op in ("REQUEST_INSTALL_PACKAGES", "ACCESS_RESTRICTED_SETTINGS"):
        found = re.findall(rf"\b{op}: (\w+)", ops)
        check(f"{phase}: appop {op} allow", found and set(found) == {"allow"}, str(found))
    listed = shell("settings get secure enabled_accessibility_services").strip()
    enabled = shell("settings get secure accessibility_enabled").strip()
    check(f"{phase}: réglages d'accessibilité inchangés", listed == SERVICE and enabled == "1", f"{listed} / {enabled}")
    config = shell("am get-config")
    check(f"{phase}: langue fr-FR", "fr-rFR" in config, config.splitlines()[0] if config else "")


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


def check_update_search(phase, before, after):
    """1.7.1 looks for releases in the maintainer's repository and the TV holds "1.8". 1.8 has no migration for it: it
    keeps that answer, does not search again within 24 h, and "1.8" is not newer than itself."""
    got = (after.get("upd_ver"), after.get("upd_time"))
    check(f"{phase}: réponse « 1.8 » reprise, pas de nouvelle recherche avant 24 h",
          got == (("string", "1.8"), before.get("upd_time")), f"avant {before.get('upd_time')} / après {got}")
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


def hidden_apps():
    """(apps of the image to keep out of the row, as the TV's own are; those of them 1.8 counts as phone apps)."""
    def query(category):
        return launcher_packages(shell("cmd package query-activities --brief -a android.intent.action.MAIN "
                                       f"-c android.intent.category.{category}"))
    tv, phone = query("LEANBACK_LAUNCHER"), query("LAUNCHER")
    system = {line.split(":", 1)[1].strip() for line in shell("pm list packages -s").splitlines() if ":" in line}
    ours = {PKG, "com.android.tv.settings", *(pkg for pkg, _ in ROW)}
    hidden = (tv | phone) - ours
    return hidden, (phone - tv) & system & hidden


def inject_prefs(shows):
    """Writes home.xml and the Shows picture into the old app, as root. Returns (xml, phone apps hidden)."""
    # Preferences are written while nothing of Plume runs (it holds them in memory and would write over them).
    shell("input keyevent KEYCODE_HOME")
    time.sleep(3)
    shell(f"am force-stop {PKG}")
    time.sleep(3)
    hidden, extras = hidden_apps()
    print(f"applis de l'image masquées : {sorted(hidden)} ; applis téléphone parmi elles : {sorted(extras)}", flush=True)
    with open(os.path.join(HERE, "home.xml")) as f:
        xml = injected_xml(f.read(), int(time.time() * 1000), hidden)
    local = os.path.join(OUT, "home-injected.xml")
    save("home-injected.xml", xml)
    adb("push", local, "/data/local/tmp/home.xml")
    adb("push", shows, "/data/local/tmp/shows.jpg")
    owner = shell(f"stat -c %u:%g /data/data/{PKG}").strip()
    folder = os.path.dirname(PREFS)
    shell(f"mkdir -p {folder} && rm -f {PREFS} {PREFS}.bak && cp /data/local/tmp/home.xml {PREFS}"
          f" && chown {owner} {folder} {PREFS} && chmod 771 {folder} && chmod 660 {PREFS} && restorecon -R {folder}")
    shell(f"mkdir -p {FILES} && cp /data/local/tmp/shows.jpg {FILES}/shows.jpg"
          f" && chown {owner} {FILES} {FILES}/shows.jpg && chmod 771 {FILES} && chmod 600 {FILES}/shows.jpg"
          f" && restorecon -R {FILES}")
    return xml, extras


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


def build_row_apps(out):
    """Tiny sideloaded apps with a TV launcher entry and no code, for the row to hold what the TV's does."""
    home = os.environ["ANDROID_HOME"]
    def newest(pattern):
        return max(glob.glob(os.path.join(home, pattern)), key=lambda p: [int(x) for x in re.findall(r"\d+", p)])
    tools, jar = newest("build-tools/*"), newest("platforms/android-*/android.jar")
    os.makedirs(out, exist_ok=True)
    with tempfile.TemporaryDirectory() as work:
        key = os.path.join(work, "row.p12")
        subprocess.run(["keytool", "-genkeypair", "-keystore", key, "-storetype", "pkcs12", "-storepass", "row-apps",
                        "-alias", "row", "-keyalg", "RSA", "-keysize", "2048", "-validity", "2", "-dname", "CN=row"], check=True)
        for pkg, label in ROW:
            manifest, raw = os.path.join(work, "AndroidManifest.xml"), os.path.join(work, "raw.apk")
            with open(manifest, "w") as f:
                f.write(f'''<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="{pkg}">
<uses-sdk android:minSdkVersion="26" android:targetSdkVersion="34" />
<application android:label="{label}" android:hasCode="false">
<activity android:name="android.app.Activity" android:exported="true"><intent-filter>
<action android:name="android.intent.action.MAIN" /><category android:name="android.intent.category.LEANBACK_LAUNCHER" />
</intent-filter></activity></application></manifest>''')
            apk = os.path.join(out, pkg + ".apk")
            subprocess.run([os.path.join(tools, "aapt2"), "link", "-o", raw, "--manifest", manifest, "-I", jar], check=True)
            subprocess.run([os.path.join(tools, "zipalign"), "-f", "4", raw, apk], check=True)
            subprocess.run([os.path.join(tools, "apksigner"), "sign", "--ks", key, "--ks-pass", "pass:row-apps", apk], check=True)
            print(apk)


def scenario(old_apk, new_apk, repli_apk, new_code, new_name):
    prepare()
    for pkg, _ in ROW:
        adb("install", os.path.join(os.environ["ROW_APPS"], pkg + ".apk"), timeout=300)

    # ----- the old Plume, set up as the TV's -----
    adb("install", old_apk, timeout=300)
    code, name, first_install, _ = package_info()
    check("ancien: versionCode 10, versionName 1.7.1", (code, name) == (10, "1.7.1"), f"{code} ({name})")
    adb("logcat", "-c")
    launch()
    runtime = grant_runtime()
    if not ROOT:
        check("ancien: l'image TV connaît les deux autorisations de la télé",
              set(runtime) == {"READ_TV_LISTINGS", "BLUETOOTH_CONNECT"}, str(runtime))
    shell(f"pm grant {PKG} android.permission.WRITE_SECURE_SETTINGS")
    granted = (*runtime, "WRITE_SECURE_SETTINGS")
    for op in ("REQUEST_INSTALL_PACKAGES", "ACCESS_RESTRICTED_SETTINGS"):
        shell(f"appops set {PKG} {op} allow")

    shows = os.path.join(HERE, "..", "..", "screensaver", "andes.jpg")  # 1920x1080
    with open(shows, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    extras = None
    if ROOT:
        xml, extras = inject_prefs(shows)
    shell("input keyevent KEYCODE_BACK")  # a permission box or the first-run card still on screen
    shell(f"mkdir -p {os.path.dirname(WALLPAPER)}")
    adb("push", shows, WALLPAPER)

    print(shell(f"cmd package set-home-activity {ACTIVITY}").strip())
    shell(f"settings put secure enabled_accessibility_services {SERVICE}")
    shell("settings put secure accessibility_enabled 1")
    adb("logcat", "-c")
    check("ancien: Plume se lance et reste au premier plan", launch(), resumed_activity())
    check_home("ancien")
    check_home_key("ancien")
    check_service("ancien")
    check_state("ancien", granted)
    check_wallpaper_file("ancien", digest)
    check_shows_file("ancien", "shows.jpg", digest)
    check_no_crash("ancien")
    screenshot("ancien-accueil")
    row = capture_ui("ancien", badge=True if ROOT else None)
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
    check_state("nouveau", granted)
    after = check_prefs("nouveau", before, version_name=new_name, extras=extras)
    if ROOT:
        check_update_search("nouveau", before, after)
    check_wallpaper_file("nouveau", digest)
    check_shows_file("nouveau", "shows-hd.jpg", digest)
    check_no_crash("nouveau")
    capture_ui("nouveau", badge=False, row=row)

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
    check_state("redémarrage", granted)
    screenshot("redemarrage-accueil")
    check_home_key("redémarrage")
    check_prefs("redémarrage", before, version_name=new_name, extras=extras)
    check_wallpaper_file("redémarrage", digest)
    check_shows_file("redémarrage", "shows-hd.jpg", digest)
    check_no_crash("redémarrage")

    # ----- the way back -----
    install_over("repli", repli_apk, 12, "1.7.1", first_install)
    check_home("repli")
    check_service("repli")
    check_state("repli", granted)
    check_prefs("repli", before, version_name=new_name, extras=extras)
    check_wallpaper_file("repli", digest)
    check_no_crash("repli")
    # 1.7.1 again finds the "1.8" kept in upd_ver newer than itself: its red dot comes back.
    capture_ui("repli", badge=True if ROOT else None, row=row)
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
    if sys.argv[1:2] == ["--row-apps"]:
        return build_row_apps(sys.argv[2])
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
