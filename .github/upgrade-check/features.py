#!/usr/bin/env python3
"""Uses the new Plume's features on a French Android TV emulator, after an update over the old one, with the remote
only (D-pad keys; the one `input tap` is the last experiment, about touch mode), and checks what each key did.

Usage: features.py OLD.apk NEW.apk REPLI.apk NEW_VERSION_CODE NEW_VERSION_NAME OUT_DIR
       features.py --selftest

RES_DIR holds the new Plume's res/values and res/values-fr, so the labels looked for are the ones it ships.
SECTIONS (comma list) limits the run to some of them.
"""
import os
import re
import subprocess
import sys
import time
import traceback
import xml.etree.ElementTree as ET

import upgrade as u

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = u.PKG
shell, adb, check, wait_for = u.shell, u.adb, u.check, u.wait_for
FR, EN = {}, {}
SEEN = {}  # page -> texts read on it
RED = 398  # evdev KEY_RED: KEYCODE_PROG_RED in Generic.kl
LAUNCHER = "com.google.android.tvlauncher"


# ---------- strings ----------

def unescape(text):
    text = re.sub(r"[ \t\r\n]+", " ", text or "").strip(" ")
    if len(text) > 1 and text[0] == text[-1] == '"':
        text = text[1:-1]
    return text.replace("\\n", "\n").replace("\\'", "'").replace('\\"', '"').replace("\\@", "@").replace("\\?", "?")


def load_strings(folder):
    out = {}
    if os.path.isdir(folder):
        for name in sorted(os.listdir(folder)):
            for node in ET.parse(os.path.join(folder, name)).getroot():
                if node.tag == "string":
                    out[node.get("name")] = unescape("".join(node.itertext()))
    return out


def S(name, *args):
    text = FR[name]
    for i, value in enumerate(args, 1):
        text = text.replace(f"%{i}$s", str(value)).replace(f"%{i}$d", str(value))
    return text.replace("%%", "%")


def selftest():
    assert unescape("L\\'accès  \\\"x\\\"") == "L'accès \"x\""
    assert '"data": [398]' in uinput_key(RED) and '"events": [1, 398, 1, 0, 0, 0]' in uinput_key(RED)
    line = "I ActivityManager: Force stopping a.b appid=1 user={}: {}\n"
    assert list(force_stops(line.format(0, "from pid 5"))) == ["a.b"]
    assert not force_stops(line.format(-1, "installPackageLI") + line.format(0, "pkg removed") + line.format(0, "update pkg"))
    print("selftest ok")


# ---------- device ----------

def note(text):
    print(f"OBS  {text}", flush=True)
    with open(os.path.join(u.OUT, "observations.txt"), "a") as f:
        f.write(text + "\n")


def shot(name):
    png = adb("exec-out", "screencap", "-p", binary=True)
    u.save(name + ".png", png)
    return png


def key(*names, pause=0.6):
    for name in names:
        shell(f"input keyevent KEYCODE_{name}")
        time.sleep(pause)


def ok():
    key("DPAD_CENTER", pause=1.8)


def hold_ok():
    shell("input keyevent --longpress KEYCODE_DPAD_CENTER")
    time.sleep(1.8)


def uinput_key(code):
    return u.uinput_home().replace("172", str(code))


def press(code):
    """One key through InputReader, so that Plume's service sees it as the remote's."""
    wait_for(u.service_bound, 30, 1)
    r = subprocess.run(["adb", "shell", "uinput", "-"], input=uinput_key(code), capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or r.stdout.strip() or r.stderr.strip():
        print(f"uinput : {r.returncode} {r.stdout} {r.stderr}", flush=True)


def front():
    return u.resumed_activity()


def plume_front():
    return front().startswith(PKG + "/")


def tree():
    """The window on screen. uiautomator unbinds accessibility services while it reads: wait for ours to be back."""
    root = ET.Element("hierarchy")
    for _ in range(5):
        shell("rm -f /sdcard/ui.xml")
        shell("uiautomator dump /sdcard/ui.xml", check=False)
        text = shell("cat /sdcard/ui.xml", check=False)
        if "<hierarchy" in text:
            root = ET.fromstring(text[text.index("<hierarchy"):].encode())
            break
        time.sleep(2)
    wait_for(u.service_bound, 15, 0.5)
    return root


def label(node):
    if node is None:
        return []
    return [t for n in node.iter("node") for t in (n.get("text"), n.get("content-desc")) if t]


def focused(root):
    found = [n for n in root.iter("node") if n.get("focused") == "true"]
    return found[-1] if found else None


def bounds(node):
    return tuple(map(int, re.findall(r"-?\d+", node.get("bounds"))))


def by_id(root, name):
    return next((n for n in root.iter("node") if n.get("resource-id") == f"{PKG}:id/{name}"), None)


def texts(root):
    return [n.get("text") for n in root.iter("node") if n.get("text")]


def title(root=None):
    node = by_id(root if root is not None else tree(), "settingsTitle")
    return node.get("text") if node is not None else None


def page_id():
    """(crumb, title): a section and a page inside it may share their title (Screensaver)."""
    root = tree()
    crumb = by_id(root, "settingsCrumb")
    return None if crumb is None and title(root) is None else (None if crumb is None else crumb.get("text"), title(root))


def has(text, root=None):
    return any(text in t for t in label(root if root is not None else tree()))


def focus_info(root=None):
    f = focused(root if root is not None else tree())
    return "aucun focus" if f is None else f"{label(f)[:4]} {f.get('bounds')} {f.get('resource-id') or f.get('class')}"


def focus_text(wanted, scope=None, tries=70, prefix=False):
    """D-pad only, until the focused view says [wanted]. [scope]: the id of the view to look for the target in."""
    last, stuck = None, 0
    match = (lambda t: t.startswith(wanted)) if prefix else (lambda t: t == wanted)
    for _ in range(tries):
        root = tree()
        f = focused(root)
        if f is not None and any(match(t) for t in label(f)):
            return True
        area = by_id(root, scope) if scope else None
        area = root if area is None else area
        headings = (f"{PKG}:id/settingsTitle", f"{PKG}:id/settingsCrumb")
        target = next((n for n in area.iter("node") if n.get("resource-id") not in headings
                       and any(match(t) for t in (n.get("text"), n.get("content-desc")) if t)), None)
        move = "DPAD_DOWN"
        if f is not None and target is not None:
            x1, y1, x2, y2 = bounds(f)
            tx, ty = u.centre(target)
            if ty > y2:
                move = "DPAD_DOWN"
            elif ty < y1:
                move = "DPAD_UP"
            elif tx > x2:
                move = "DPAD_RIGHT"
            elif tx < x1:
                move = "DPAD_LEFT"
        state = None if f is None else (f.get("bounds"), tuple(label(f)))
        stuck = stuck + 1 if state == last else 0
        last = state
        if stuck >= 2:
            move = ["DPAD_DOWN", "DPAD_RIGHT", "DPAD_LEFT", "DPAD_UP"][(stuck - 2) % 4]
        if stuck > 8:
            break
        key(move, pause=0.4)
    print(f"focus introuvable : {wanted!r} ; {focus_info()}", flush=True)
    return False


def cover_ride(prefix, appear=15, limit=240):
    """(Memory's cover showed, it is gone). No uiautomator here: it would unbind the service that does the work."""
    if not wait_for(u.cover_up, appear, 1):
        return False, True
    start, i = time.time(), 0
    while u.cover_up() and time.time() - start < limit:
        if i < 4 or i % 6 == 0:
            shot(f"{prefix}-couverture-{i:02d}")
        i += 1
        time.sleep(1.5)
    print(f"{prefix}: couverture affichée {time.time() - start:.0f} s", flush=True)
    return True, not u.cover_up()


def go_home():
    """Plume's home screen with nothing open: the Home intent closes the panel, All apps and any edit."""
    wait_for(lambda: not u.cover_up(), 200, 2)
    wait_for(u.service_bound, 30, 1)
    shell(f"am start -a android.intent.action.MAIN -c android.intent.category.HOME -n {u.ACTIVITY}")
    time.sleep(3)
    if u.cover_up():
        cover_ride("attente")
        time.sleep(3)
    for _ in range(3):
        root = tree()
        if by_id(root, "clock") is not None and by_id(root, "settingsTitle") is None:
            break
        key("BACK", pause=2)
    return plume_front()


def bar_names():
    return [S(n) for n in ("network_settings", "sources", "all_apps", "settings", "plume_settings", "isl_timers",
                           "act_power", "recent_apps", "screensaver", "play_featured", "remote_battery")]


def short(desc):
    return S("remote_battery") if desc and desc.startswith(S("remote_battery")) else desc


def bar(root=None):
    root = root if root is not None else tree()
    names = bar_names()
    found = [n for n in root.iter("node") if n.get("package") == PKG and short(n.get("content-desc")) in names
             and u.centre(n)[1] < 200 and u.centre(n)[0] > 700]
    return sorted(found, key=lambda n: u.centre(n)[0])


def bar_list(root=None):
    return [short(n.get("content-desc")) for n in bar(root)]


def on_bar(f):
    return f is not None and short(f.get("content-desc")) in bar_names() and u.centre(f)[1] < 200


def focus_top(name):
    """From the home screen to the top bar icon [name], by Up, Left and Right."""
    for _ in range(14):
        root = tree()
        f = focused(root)
        if not on_bar(f):
            key("DPAD_UP", pause=0.5)
            continue
        if short(f.get("content-desc")) == name:
            return True
        target = next((n for n in bar(root) if short(n.get("content-desc")) == name), None)
        if target is None:
            break
        key("DPAD_RIGHT" if u.centre(target)[0] > u.centre(f)[0] else "DPAD_LEFT", pause=0.4)
    print(f"icône introuvable : {name!r} ; barre {bar_list()} ; {focus_info()}", flush=True)
    return False


def open_settings():
    go_home()
    if not focus_top(S("plume_settings")):
        return False
    ok()
    time.sleep(1)
    if title() == S("enter_pin"):  # p6 left a PIN on
        enter_pin()
    return back_to(S("plume_settings"))


def back_to(wanted):
    for _ in range(7):
        now = title()
        if now == wanted:
            return True
        if now is None:
            return False
        key("BACK", pause=1.5)
    return False


def open_row(name, prefix=False, scope="settingsPanel"):
    if not focus_text(name, scope=scope, prefix=prefix):
        return False
    ok()
    return True


def launch_other(pkg):
    shell(f"monkey -p {pkg} -c android.intent.category.LEANBACK_LAUNCHER 1", check=False)
    time.sleep(6)


def leave_home():
    """A full-screen app, then Home: only that stops Plume and locks it again (TV settings is a side panel over it)."""
    launch_other("com.google.android.youtube.tv")
    check("verrou: une appli plein écran est passée devant", not plume_front(), front())
    return home_from_app()


def home_from_app():
    press(172)
    landed = wait_for(plume_front, 20, 1)
    time.sleep(4)  # Cue's access card is posted 1.5 s after Plume resumes
    return landed


def pid(pkg):
    return shell(f"pidof {pkg}", check=False).strip()


def stopped_flag(pkg):
    found = re.search(r"User 0:[^\n]*?\bstopped=(\w+)", shell(f"dumpsys package {pkg}"))
    return found.group(1) if found else "?"


def activities(category):
    out = shell(f"cmd package query-activities --brief -a android.intent.action.MAIN -c android.intent.category.{category}")
    return {line.strip().split("/")[0] for line in out.splitlines() if "/" in line}


def leanback():
    return sorted(activities("LEANBACK_LAUNCHER"))


def touch_mode():
    found = re.findall(r"(?i)\b(?:m?in ?touch ?mode\w*)\s*[=:]\s*(\w+)", shell("dumpsys window") + shell("dumpsys input", check=False))
    return ",".join(found) or "?"


# ---------- setup: French, old Plume in use, update ----------

def device_locale():
    return shell("am get-config", check=False) + shell("getprop persist.sys.locale")


def french():
    return "fr-rFR" in device_locale() or "fr-FR" in device_locale()


def ensure_french():
    if french():
        note("Langue : fr-FR posée au démarrage de l'émulateur (-prop persist.sys.locale)")
        return True
    # A user build refuses setprop: choose the language in TV settings, with the remote.
    shell("am start -a android.settings.LOCALE_SETTINGS")
    time.sleep(5)
    shot("langue-liste")
    wanted = "Français (France)"
    for move, steps in (("DPAD_DOWN", 90), ("DPAD_UP", 180)):
        for _ in range(steps):
            f = focused(tree())
            now = label(f)
            if any(t.startswith("Français") for t in now):
                print(f"langue sous le focus : {now}", flush=True)
                ok()
                time.sleep(4)
                root = tree()
                if has(wanted, root) or any("France" in t for t in texts(root)):
                    focus_text("France", tries=40)
                    ok()
                    time.sleep(6)
                if french():
                    break
                key("BACK")
            key(move, pause=0.2)
        if french():
            break
    shot("langue-choisie")
    key("BACK", "BACK", "BACK", pause=1)
    note(f"Langue après les réglages TV : {device_locale().strip()[:200]}")
    return french()


def setup(old_apk, new_apk, new_code):
    u.prepare()
    check("appareil réglé en fr-FR", ensure_french(), device_locale().strip()[:200])
    adb("install", old_apk, timeout=300)
    u.launch()
    for permission in ("READ_TV_LISTINGS",):  # not Bluetooth: the battery section answers that prompt itself
        out = shell(f"pm grant {PKG} android.permission.{permission} 2>&1", check=False)
        print(f"pm grant {permission}: {out.strip() or 'ok'}", flush=True)
    shell(f"appops set {PKG} ACCESS_RESTRICTED_SETTINGS allow")
    print(shell(f"cmd package set-home-activity {u.ACTIVITY}").strip())
    shell(f"settings put secure enabled_accessibility_services {u.SERVICE}")
    shell("settings put secure accessibility_enabled 1")
    wait_for(u.service_bound, 60)
    key("BACK", pause=2)
    u.launch()
    cover_ride("ancien", appear=5)
    shot("ancien-accueil-fr")
    check("ancien: versionCode 8", u.package_info()[0] == 8, str(u.package_info()[:2]))
    adb("logcat", "-c")
    result = adb("install", "-r", new_apk, timeout=300)
    check("mise à jour: adb install -r réussit", "Success" in result, result)
    check(f"mise à jour: versionCode {new_code}", u.package_info()[0] == new_code)


def capabilities():
    dump = shell("dumpsys accessibility")
    at = dump.find(f"label={u.SERVICE_LABEL}")
    found = re.findall(r"capabilities=(\d+)", dump[max(0, at - 200):at + 900]) if at >= 0 else []
    return found, dump[max(0, at - 100):at + 600] if at >= 0 else dump[:1500]


# ---------- 1. focus at the first launch ----------

def p1_focus():
    time.sleep(10)
    note(f"p1: après install -r, activité au premier plan sans rien faire : {front()}")
    if not plume_front():
        press(172)
        wait_for(plume_front, 20, 1)
    note(f"p1: mode tactile (dumpsys) avant toute touche : {touch_mode()}")
    shown, gone = cover_ride("p1-premier-lancement", appear=10)
    note(f"p1: couverture Mémoire au premier lancement : {'oui' if shown else 'non'}")
    check("p1: la couverture éventuelle disparaît", gone)
    time.sleep(6)
    shot("p1-01-premier-lancement-sans-touche")
    root = tree()
    wanted = S("whats_new_card_title", NAME)
    card = check("p1: carte « Nouveautés » affichée au premier lancement", has(wanted, root), str(texts(root)[:12]))
    if card:
        note(f"p1: textes de la carte Nouveautés : {texts(root)}")
        check("p1: focus sur « Terminé » à l'ouverture de la carte", S("done") in label(focused(root)), focus_info(root))
        ok()
        time.sleep(2)
        shot("p1-02-apres-nouveautes-sans-touche")
        root = tree()
        note(f"p1: après la carte Nouveautés, sans touche D-pad : {focus_info(root)}")
        check("p1: un élément de l'accueil a le focus après la carte Nouveautés", focused(root) is not None, focus_info(root))
        key("DPAD_RIGHT", pause=1.5)
        shot("p1-03-apres-nouveautes-premier-appui-droite")
        note(f"p1: après le premier appui Droite : {focus_info()}")
    # Cue's card comes at a resume with no other card open: go to another app and press Home.
    for attempt in range(2):
        away = u.other_app_in_front()
        landed = home_from_app()
        check("p1: la touche Accueil ramène à Plume", away and landed, f"{away} -> {front()}")
        root = tree()
        if has(S("isl_access_card_title"), root):
            break
    cue = has(S("isl_access_card_title"), root)
    check("p1: carte « Cue » affichée", cue, str(texts(root)[:12]))
    shot("p1-04-carte-cue")
    if cue:
        note(f"p1: textes de la carte Cue : {texts(root)}")
        check("p1: focus visible dans la carte Cue", S("isl_access_give") in label(focused(root)), focus_info(root))
        check("p1: « Plus tard » atteint à la télécommande", focus_text(S("setup_not_now"), tries=6))
        ok()
        time.sleep(2)
        shot("p1-05-apres-cue-sans-touche")
        root = tree()
        note(f"p1: après la carte Cue, sans touche D-pad : {focus_info(root)}")
        check("p1: un élément de l'accueil a le focus après la carte Cue", focused(root) is not None, focus_info(root))
        key("DPAD_RIGHT", pause=1.5)
        shot("p1-06-apres-cue-premier-appui-droite")
        root = tree()
        check("p1: focus présent après le premier appui D-pad", focused(root) is not None, focus_info(root))
        key("DPAD_UP", pause=1.5)
        shot("p1-07-haut")
        note(f"p1: après Haut : {focus_info()}")
    found, extract = capabilities()
    note(f"p1: capacités du service après mise à jour : {found}")
    print(extract, flush=True)
    u.check_service("p1")


# ---------- 3. memory ----------

def app_label(pkg):
    """The name the tile of [pkg] carries, read from All apps."""
    return {"com.google.android.youtube.tv": "YouTube", "com.google.android.youtube.tvmusic": "YouTube Music",
            "com.google.android.play.games": "Play Jeux", "com.android.vending": "Google Play Store",
            "com.android.tv": "Live TV"}.get(pkg)


def force_stops(log):
    """{package: its « Force stopping » line} in [log], leaving out those of an install or an update."""
    return {found.group(1): found.group(0).strip() for found in re.finditer(r"Force stopping (\S+) .*", log)
            if not re.search(r"user=-?\d+: .*(installPackage|update|removed)", found.group(0))}


def stops():
    return force_stops(adb("logcat", "-d", "-s", "ActivityManager:I"))


def restart_plume(phase, new_apk):
    """An update restarts Plume's process, which ends the apps again. No Home key here: under the cover it cancels."""
    adb("logcat", "-c")
    adb("install", "-r", new_apk, timeout=300)
    if not wait_for(u.cover_up, 20, 1):
        wait_for(u.service_bound, 30, 1)
        shell(f"am start -n {u.ACTIVITY}")
    check(f"{phase}: la couverture s'affiche", wait_for(u.cover_up, 30, 1))


def stop_and_check(phase, targets, allowed):
    """No uiautomator dump while Memory works: it does not see the accessibility window and suspends the services.
    Screen captures at about 1 s, 3 s and at the end; ActivityManager's log says what was really stopped. [targets]: the
    apps of the list that were running, each of which needs its own « Force stopping » line. [allowed]: every package
    Plume's list may hold; a « Force stopping » of any other one means a wrong page was tapped."""
    time.sleep(1)
    shot(f"{phase}-1s")
    time.sleep(2)
    shot(f"{phase}-3s")
    seen = []

    def over():  # all done, or the cover came and went: nothing more will be stopped
        seen.append(u.cover_up())
        done = stops()
        return all(p in done for p in targets) or (any(seen) and not seen[-1])

    wait_for(over, 120, 1)
    time.sleep(4)  # the cover shows its result from about 3 s to 6 s after the last app
    shot(f"{phase}-fin")
    wait_for(lambda: not u.cover_up(), 200, 2)  # the list may go on past [targets]
    time.sleep(10)
    shot(f"{phase}-apres")
    check(f"{phase}: Plume reste devant, couverture partie", plume_front() and not u.cover_up(), front())
    done = stops()
    check(f"{phase}: des applis à arrêter tournaient", targets)
    for pkg in targets:
        check(f"{phase}: {pkg} arrêtée (sa ligne « Force stopping » au journal)", pkg in done,
              f"pidof={pid(pkg)!r} stopped={stopped_flag(pkg)}")
    wrong = [line for pkg, line in done.items() if pkg not in allowed]
    check(f"{phase}: aucun autre paquet arrêté", not wrong, str(wrong))


def p3_memory(new_apk):
    installed = leanback()
    note(f"p3: applis leanback de l'image : {installed}")
    wanted = [p for p in ("com.google.android.youtube.tv", "com.google.android.youtube.tvmusic", "com.google.android.play.games",
                          "com.android.vending", "com.android.tv") if p in installed]
    go_home()
    row = by_id(tree(), "appRow")
    note(f"p3: tuiles de la ligne d'accueil : {label(row)}")
    # The first one is opened as a user does, from its tile; the others with their launcher intent.
    first = app_label(wanted[0])
    if first and focus_text(first, scope="appRow", tries=25):
        ok()
        time.sleep(8)
        note(f"p3: tuile « {first} » ouverte à la télécommande : {front()}")
    else:
        note("p3: tuile de la première appli non trouvée dans la ligne, lancée par son intention")
        launch_other(wanted[0])
    if not pid(wanted[0]):
        launch_other(wanted[0])
    for pkg in wanted[1:3]:
        launch_other(pkg)
    targets = [p for p in wanted[:3] if pid(p)]
    note(f"p3: applis réellement lancées : {[(p, pid(p), stopped_flag(p)) for p in wanted[:3]]}")
    check("p3: au moins une appli lancée avant l'arrêt", targets)
    check("p3: retour à Plume par la touche Accueil", home_from_app(), front())
    check("p3: les réglages s'ouvrent", open_settings())
    check("p3: section Mémoire ouverte", open_row(S("section_memory")) and title() == S("section_memory"), str(title()))
    shot("p3-01-memoire")
    check("p3: ligne « Arrêter les autres accueils » atteinte", focus_text(S("stop_homes"), scope="settingsPanel"))
    before = shot("p3-02-accueils-avant")
    box = bounds(focused(tree()))
    ok()
    off = shot("p3-03-accueils-bascule")
    ok()
    back_on = shot("p3-04-accueils-remis")
    check("p3: l'interrupteur « autres accueils » change puis revient", u.pixels(before, box) != u.pixels(off, box)
          and u.pixels(off, box) != u.pixels(back_on, box))
    check("p3: page « Applis à arrêter » ouverte", open_row(S("stop_apps")) and title() == S("stop_apps"), str(title()))
    time.sleep(2)
    shot("p3-05-applis-a-arreter")
    rows = texts(by_id(tree(), "settingsPanel") or tree())
    note(f"p3: page Applis à arrêter : {rows}")
    picked = []
    for pkg in targets[:2]:
        name = app_label(pkg)
        if name and focus_text(name, scope="settingsPanel", tries=30):
            ok()
            f = focused(tree())
            shot(f"p3-06-choisie-{len(picked)}")
            if check(f"p3: « {name} » choisie (valeur « {S('on')} »)", S("on") in label(f), str(label(f))):
                picked.append(pkg)
    key("BACK", pause=2)
    root = tree()
    check("p3: la ligne « Applis à arrêter » compte les applis choisies",
          focused(root) is not None and str(len(picked)) in label(focused(root)), focus_info(root))
    shot("p3-07-memoire-choisies")
    print("p3: avant l'arrêt :", [(p, pid(p), stopped_flag(p)) for p in targets], flush=True)
    check("p3: les applis tournent encore juste avant l'arrêt", all(pid(p) for p in targets),
          str([(p, pid(p)) for p in targets]))
    check("p3: « Arrêter les applis en cours » atteint", focus_text(S("stop_now"), scope="settingsPanel"))
    # « Arrêter les applis en cours » ends every app Plume could list, home screens included, not only the picked ones
    # (Stop.all); at Plume's start it is the home screens (switch on) and the picked ones.
    others_homes = activities("HOME") - {PKG}
    listed = (others_homes | activities("LEANBACK_LAUNCHER")) - {PKG}
    at_start = others_homes | set(picked)
    note(f"p3: liste visée par « Arrêter les applis en cours » : {sorted(listed)}")
    note(f"p3: liste visée au démarrage de Plume : {sorted(at_start)}")
    wait_for(u.service_bound, 30, 1)  # the last dump suspended it
    time.sleep(5)
    running = sorted(p for p in listed if pid(p))
    note(f"p3: applis de la liste en marche avant « tout arrêter » : {[(p, stopped_flag(p)) for p in running]}")
    adb("logcat", "-c")
    shell("input keyevent KEYCODE_DPAD_CENTER")
    stop_and_check("p3-arret", running, listed)
    u.check_no_crash("p3-arret")
    check("p3: deux applis choisies, pour que deux pages puissent se confondre", len(picked) >= 2, str(picked))
    if not picked:
        return
    # The picked apps are also ended when Plume starts: an update restarts its process.
    launch_other(picked[0])
    check("p3: appli choisie en marche avant le redémarrage de Plume", pid(picked[0]))
    restart_plume("p3-demarrage", new_apk)
    stop_and_check("p3-demarrage", picked[:1], at_start)
    u.check_service("p3-demarrage")

    def other_homes_switch(shot_name):
        """Presses « Arrêter les autres accueils »; True when it then looks off. Its state has no text to read."""
        reached = open_settings() and open_row(S("section_memory")) and focus_text(S("stop_homes"), scope="settingsPanel")
        if not reached:
            return None
        ok()
        now = u.pixels(shot(shot_name), box)

        def differences(png):
            return sum(a != b for a, b in zip(now, u.pixels(png, box)))
        return differences(off) < differences(back_on)

    # The picked apps alone, again and again: a page of Settings read as the next one's only shows now and then.
    homes_off = other_homes_switch("p3-08-accueils-coupes") is True
    check("p3: « Arrêter les autres accueils » coupé pour les répétitions", homes_off, focus_info())
    allowed = set(picked) if homes_off else at_start
    for turn in range(1, 4):
        phase = f"p3-repetition-{turn}"
        go_home()  # waits for the cover to be gone
        for pkg in picked:
            launch_other(pkg)
        running = [p for p in picked if pid(p)]
        check(f"{phase}: les applis choisies tournent avant le redémarrage de Plume", len(running) == len(picked),
              str([(p, pid(p)) for p in picked]))
        restart_plume(phase, new_apk)
        stop_and_check(phase, running, allowed)
        u.check_service(phase)
        u.check_no_crash(phase)
    if homes_off:
        check("p3: « Arrêter les autres accueils » remis", other_homes_switch("p3-09-accueils-remis") is False, focus_info())


# ---------- 2. every settings page ----------

def walk(slug, limit=70):
    """Down through a page until it wraps or stops, keeping its texts and a capture of each new screenful."""
    seen, captured, count = [], set(), 0
    page = SEEN.setdefault(slug, [])
    for i in range(limit):
        root = tree()
        panel = by_id(root, "settingsPanel")
        visible = texts(panel if panel is not None else root)
        if i == 0 or set(visible) - captured:
            shot(f"p2-{slug}-{count:02d}")
            count += 1
            captured |= set(visible)
        page.extend(t for t in visible if t not in page)
        f = focused(root)
        now = (tuple(label(f)), None if f is None else f.get("class"))
        if now in seen:
            break
        seen.append(now)
        key("DPAD_DOWN", pause=0.5)
    print(f"----- {slug} ({title()}) : {page}", flush=True)


def sub(parent, slug, row, children=(), prefix=False):
    """Opens [row] of the page [parent], walks it and its [children], and comes back."""
    before = page_id()
    if not open_row(row, prefix=prefix):
        note(f"p2: ligne « {row} » non atteinte depuis « {parent} »")
        return
    time.sleep(1.5)
    now = title()
    walk(slug)
    if now is None:
        note(f"p2: « {row} » quitte les réglages vers {front()}")
    for child in children:
        sub(now, *child)
    for _ in range(5):
        if page_id() == before:
            return
        key("BACK", pause=1.8)
        if title() is None:
            break
    if page_id() != before:
        note(f"p2: retour de « {row} » : page « {title()} » au lieu de « {parent} », devant {front()}")
        open_settings()
        if parent != S("plume_settings"):
            open_row(parent)


def p2_settings():
    check("p2: les réglages Plume s'ouvrent à la télécommande", open_settings(), str(title()))
    main = S("plume_settings")
    walk("00-principal")
    wall = S("wallpaper")
    sections = [
        ("01-fond", wall, [
            ("01a-utilise", S("wall_in_use"), ()),
            ("01b-photos", S("wall_my_photos"), (("01b1-envois", S("my_uploads"), ()), ("01b2-telephone", S("add_from_phone"), ()))),
            ("01c-collection", S("wall_collection"), ()),
            ("01d-aerial", S("aerial_views"), ()),
            ("01e-automatique", S("wall_automatic"), ()),
        ]),
        ("02-style", S("section_style"), []),
        ("03-ligne", S("section_app_row"), [("03a-applis", S("apps_in_row"), ()), ("03b-pack", S("icon_pack"), ()),
                                             ("03c-rearranger", S("edit_apps_row"), ())]),
        ("04-bas", S("bottom_row"), [("04a-nom", S("row_name"), ()), ("04b-applis", S("cw_apps"), ()),
                                     ("04c-chaines", S("cw_channels"), ()), ("04d-rangees", S("cards_rows"), ())]),
        ("05-horloge", S("section_clock_weather"), [("05a-date", S("date_format"), ()), ("05b-heure", S("time_format"), ()),
                                                    ("05c-lieu", S("weather_location"), ())]),
        ("06-cue", S("isl_section"), [("06a-minuteurs", S("isl_timers"), ()), ("06b-alertes", S("isl_alert_apps"), ()),
                                      ("06c-matchs", S("isl_games"), ())]),
        ("07-veille", S("section_screensaver"), [("07a-veille", S("screensaver"), ()), ("07b-delai", S("screensaver_timing"), ())]),
        ("08-accueil", S("section_remote_home"), [("08a-touches", S("section_keys"), (("08a1-ajouter", S("key_add"), ()),)),
                                                  ("08b-apercus", S("recent_previews"), ()), ("08c-configurer", S("setup_home"), ())]),
        ("09-memoire", S("section_memory"), [("09a-applis", S("stop_apps"), ())]),
    ]
    for slug, name, children in sections:
        try:
            if title() != main and not open_settings():
                note("p2: réglages principaux perdus")
            if not open_row(name):
                note(f"p2: section « {name} » non atteinte")
                continue
            time.sleep(1.5)
            inside = title()
            check(f"p2: section « {name} » ouverte", inside == name, str(inside))
            walk(slug)
            for child in children:
                sub(inside, *child)
            back_to(main)
        except Exception as e:
            note(f"p2: section « {name} » interrompue : {e!r}")
            open_settings()
    for slug, name, children in (("10-verrou", S("lock_layout"), []), ("11-sauvegarde", S("backup"), [("11a-restaurer", S("load_settings"), ())]),
                                 ("12-majs", S("updates"), [])):
        try:
            if title() != main:
                open_settings()
            sub(main, slug, name, children)
        except Exception as e:
            note(f"p2: « {name} » interrompu : {e!r}")
    if title() != main:
        open_settings()
    if open_row(S("updates")):
        if open_row(S("check_updates")):
            time.sleep(1)
            shot("p2-12-recherche-maj")
            note(f"p2: après « Rechercher » : {texts(tree())[-4:]}")
    go_home()
    english = {EN[k]: k for k in EN if EN[k] != FR.get(k) and "%" not in EN[k] and len(EN[k]) > 2}
    english.update({"Automatic": "(en dur dans MainActivity)"})
    left = [(slug, t, english[t]) for slug, page in SEEN.items() for t in page if t in english]
    u.save("p2-textes.txt", "".join(f"## {slug}\n" + "".join(f"{t!r}\n" for t in page) for slug, page in SEEN.items()))
    note(f"p2: textes identiques à une chaîne anglaise différente du français : {left}")
    check("p2: aucun texte anglais connu à l'écran", not left, str(left[:10]))
    check("p2: au moins 20 pages parcourues", len(SEEN) >= 20, str(len(SEEN)))


# ---------- 4. the remote's battery ----------

def edit_bar(on):
    """Hold OK on the icon [on]: the bar's edit mode."""
    go_home()
    if not focus_top(on):
        return False
    hold_ok()
    return has(S("top_more"))


def to_tray(name):
    key("DPAD_DOWN", pause=0.8)
    for move in ["DPAD_RIGHT"] * 8 + ["DPAD_LEFT"] * 8:
        f = focused(tree())
        if f is not None and short(f.get("content-desc")) == name and u.centre(f)[1] > 130:
            return True
        key(move, pause=0.4)
    return False


def count_line(root=None):
    return next((t for t in texts(root if root is not None else tree()) if "icône" in t and " sur " in t), "")


def permission_up():
    return "permission" in front().lower()


def answer_permission(name, wanted):
    shot(f"p4-boite-{name}")
    root = tree()
    note(f"p4: boîte de permission : {texts(root)} ; {focus_info(root)}")
    for move in ["DPAD_DOWN"] * 3 + ["DPAD_UP"] * 4 + ["DPAD_RIGHT", "DPAD_LEFT", "DPAD_LEFT"]:
        if any(t.lower() in wanted for t in label(focused(tree()))):
            shell("input keyevent KEYCODE_DPAD_CENTER")
            return True
        key(move, pause=0.4)
    return False


def p4_battery():
    battery = S("remote_battery")
    go_home()
    start = bar_list()
    note(f"p4: barre avant : {start}")
    check("p4: mode édition de la barre ouvert en maintenant OK", edit_bar(S("isl_timers")))
    shot("p4-01-edition")
    note(f"p4: {count_line()} ; textes {texts(tree())[-6:]}")
    check("p4: icône Pile trouvée dans « Autres icônes »", to_tray(battery))
    shot("p4-02-pile-dans-le-tiroir")
    ok()
    shot("p4-03-echange")
    note(f"p4: barre pleine, mode échange : {texts(tree())[-6:]}")
    ok()
    key("BACK", pause=2)
    shot("p4-04-barre-avec-pile")
    names = bar_list()
    check("p4: la Pile est sur la barre, 5 icônes au plus", battery in names and len(names) <= 5, str(names))
    for answer, wanted in (("refus", ("ne pas autoriser", "refuser", "don’t allow", "don't allow")), ("accord", ("autoriser", "allow"))):
        go_home()
        if not check(f"p4 {answer}: icône Pile sélectionnée", focus_top(battery)):
            return
        shot(f"p4-05-{answer}-focus")
        ok()
        if not check(f"p4 {answer}: la boîte de permission s'ouvre", wait_for(permission_up, 10, 1), front()):
            note(f"p4 {answer}: textes : {texts(tree())[-8:]}")
            return
        check(f"p4 {answer}: réponse donnée à la télécommande", answer_permission(answer, wanted))
        time.sleep(0.8)
        root = tree()
        shot(f"p4-06-{answer}-message")
        seen = texts(root)
        note(f"p4 {answer}: textes après la réponse : {seen[-8:]}")
        granted = "android.permission.BLUETOOTH_CONNECT: granted=true" in u.package_info()[3]
        if answer == "refus":
            check("p4: permission refusée", not granted)
            check("p4: message du refus affiché", S("remote_permission") in seen, str(seen[-5:]))
        else:
            check("p4: permission accordée", granted)
            check("p4: message de lecture affiché", any(t in (S("remote_reading"), S("remote_not_found"))
                  or t.startswith(battery) for t in seen), str(seen[-5:]))
            time.sleep(5)
            go_home()
            focus_top(battery)
            ok()
            time.sleep(1)
            root = tree()
            shot("p4-07-seconde-lecture")
            note(f"p4: nouvel appui sur la Pile : {texts(root)[-4:]}")
    check("p4: réglages, section Accueil et télécommande", open_settings() and open_row(S("section_remote_home")))
    check("p4: ligne « Alerte de pile faible » atteinte", focus_text(S("remote_low_alert"), scope="settingsPanel"))
    time.sleep(1)
    crops = []
    for i in range(4):
        f = focused(tree())
        time.sleep(1)
        png = shot(f"p4-08-seuil-{i}")
        crops.append(u.pixels(png, bounds(f)))
        if i < 3:
            ok()
    check("p4: la valeur du seuil change à chaque OK et revient au bout de trois",
          crops[0] != crops[1] and crops[1] != crops[2] and crops[2] != crops[3] and crops[0] == crops[3],
          str([crops[i] == crops[j] for i, j in ((0, 1), (1, 2), (2, 3), (0, 3))]))
    key("DPAD_LEFT", pause=1)
    shot("p4-09-seuil-gauche")
    key("DPAD_RIGHT", pause=1)
    go_home()


# ---------- 7. editing the bar ----------

def p7_bar():
    battery = S("remote_battery")
    go_home()
    start = bar_list()
    note(f"p7: barre au départ : {start}")
    check("p7: au plus 5 icônes", 0 < len(start) <= 5, str(start))
    # move
    if not check("p7: édition ouverte", edit_bar(start[-1])):
        return
    shot("p7-01-edition")
    note(f"p7: {count_line()}")
    ok()
    shot("p7-02-soulevee")
    key("DPAD_LEFT", pause=1)
    ok()
    moved = bar_list()
    shot("p7-03-deplacee")
    check("p7: l'icône soulevée change de place", moved == start[:-2] + [start[-1], start[-2]], f"{start} -> {moved}")
    # hide
    ok()
    key("DPAD_DOWN", pause=1.5)
    hidden = bar_list()
    shot("p7-04-retiree")
    check("p7: Bas retire l'icône", len(hidden) == len(moved) - 1, f"{moved} -> {hidden}")
    note(f"p7: {count_line()}")
    # add back (the focus is on it, in the tray)
    ok()
    ok()
    added = bar_list()
    shot("p7-05-rajoutee")
    check("p7: OK dans le tiroir la remet sur la barre", len(added) == len(moved), f"{hidden} -> {added}")
    # a full bar takes no sixth icon
    key("DPAD_DOWN", pause=1)
    ok()
    swapping = bar_list()
    shot("p7-06-barre-pleine")
    check("p7: barre pleine, l'ajout remplace une icône (jamais 6)", len(swapping) <= 5, str(swapping))
    note(f"p7: barre pleine : {texts(tree())[-6:]}")
    key("BACK", pause=1.5)
    check("p7: Retour annule l'échange", bar_list() == added, f"{added} / {bar_list()}")
    key("BACK", pause=1.5)
    # empty it
    for attempt in range(8):
        names = bar_list()
        if len(names) <= 1:
            break
        if not edit_bar(names[0]):
            break
        ok()
        key("DPAD_DOWN", pause=1.5)
        key("BACK", pause=1.2)
    go_home()
    last = bar_list()
    check("p7: il reste une icône après avoir tout retiré", len(last) == 1, str(last))
    if len(last) == 1:
        edit_bar(last[0])
        ok()
        shot("p7-07-derniere-soulevee")
        note(f"p7: dernière icône soulevée : {texts(tree())[-6:]}")
        key("DPAD_DOWN", pause=1.5)
        check("p7: la dernière icône ne peut pas être retirée", bar_list() == last, f"{last} -> {bar_list()}")
        shot("p7-08-derniere-apres-bas")
        note(f"p7: {count_line()}")
        key("BACK", "BACK", pause=1.5)
    # put back what the next sections need
    restore([S("all_apps"), S("plume_settings"), S("settings"), battery])


def restore(wanted):
    for name in wanted:
        go_home()
        names = bar_list()
        if name in names:
            continue
        if not edit_bar(names[0]):
            return
        if not to_tray(name):
            note(f"p7: « {name} » absent du tiroir")
            key("BACK", pause=1)
            continue
        ok()
        ok()
        key("BACK", pause=1.5)
    go_home()
    note(f"barre remise : {bar_list()}")


# ---------- 6. the tiles of the apps list, and the PIN ----------

def all_apps():
    go_home()
    if not focus_top(S("all_apps")):
        return False
    ok()
    time.sleep(2)
    return by_id(tree(), "allAppsGrid") is not None


def tile(name, phase):
    if not check(f"{phase}: liste des applis ouverte", all_apps()):
        return False
    if not check(f"{phase}: tuile « {name} » atteinte", focus_text(name, scope="allAppsGrid", tries=30)):
        return False
    shot(f"{phase}-tuile")
    ok()
    time.sleep(3)
    return True


def settings_front():
    return front().startswith("com.android.tv.settings/")


def enter_pin():
    """1111 with the remote: Up makes the 1, Right goes to the next box, OK enters."""
    for i in range(4):
        key("DPAD_UP", pause=0.3)
        if i < 3:
            key("DPAD_RIGHT", pause=0.3)
    key("DPAD_CENTER", pause=2.5)


def p6_tiles():
    android = S("settings")
    if tile("Plume", "p6-plume"):
        shot("p6-plume-ouvert")
        check("p6: la tuile « Plume » ouvre les réglages de Plume", title() == S("plume_settings"), str(title()))
        key("BACK", pause=2)
        shot("p6-plume-retour")
    if tile(android, "p6-android"):
        shot("p6-android-ouvert")
        check("p6: la tuile « Paramètres » ouvre les paramètres Android", wait_for(settings_front, 10), front())
        key("BACK", pause=2)
    # Plume settings off the bar
    if check("p6: édition sur « Paramètres de Plume »", edit_bar(S("plume_settings"))):
        ok()
        key("DPAD_DOWN", pause=1.5)
        key("BACK", pause=1.5)
        shot("p6-barre-sans-plume")
        check("p6: icône « Paramètres de Plume » retirée de la barre", S("plume_settings") not in bar_list(), str(bar_list()))
        if tile("Plume", "p6-sans-icone"):
            shot("p6-sans-icone-ouvert")
            check("p6: la tuile rouvre les réglages sans l'icône", title() == S("plume_settings"), str(title()))
    # PIN
    if title() != S("plume_settings") and not tile("Plume", "p6-pin"):
        return
    if check("p6: ligne du verrou atteinte", open_row(S("lock_layout"))):
        shot("p6-pin-choisir")
        check("p6: page de choix du code", title() == S("choose_pin"), str(title()))
        enter_pin()
        shot("p6-pin-confirmer")
        enter_pin()
        time.sleep(1)
        shot("p6-pin-verrouille")
        note(f"p6: après le code : {title()} ; {texts(tree())[-6:]}")
    # Right after choosing it, Plume deliberately does not ask: leave the home screen first.
    leave_home()
    if tile(android, "p6-pin-android"):
        shot("p6-pin-demande")
        asked = title()
        check("p6: avec un code, la tuile « Paramètres » le demande", asked == S("enter_pin") and plume_front(), f"{asked} / {front()}")
        if asked == S("enter_pin"):
            enter_pin_wrong()
            shot("p6-pin-faux")
            check("p6: un code faux est refusé", has(S("wrong_pin")) and plume_front(), str(texts(tree())[-6:]))
            enter_pin()
            check("p6: le bon code ouvre les paramètres Android", wait_for(settings_front, 10), front())
            shot("p6-pin-bon")
    leave_home()
    if tile("Plume", "p6-pin-plume"):
        asked = title()
        check("p6: la tuile « Plume » demande aussi le code", asked == S("enter_pin"), str(asked))
        if asked == S("enter_pin"):
            enter_pin()
            if open_row(S("lock_layout")):
                time.sleep(1)
                shot("p6-pin-retire")
    restore([S("plume_settings")])


def enter_pin_wrong():
    """The boxes already show nothing: 9999 (Down makes a 9)."""
    for i in range(4):
        key("DPAD_DOWN", pause=0.3)
        if i < 3:
            key("DPAD_RIGHT", pause=0.3)
    key("DPAD_CENTER", pause=2.5)


# ---------- 5. the shows wallpaper and Play ----------

def choose_shows(phase):
    if not check(f"{phase}: réglages ouverts", open_settings()):
        return
    open_row(S("wallpaper"))
    time.sleep(1)
    if not check(f"{phase}: « Automatique » ouvert", open_row(S("wall_automatic"))):
        return
    time.sleep(1)
    check(f"{phase}: tuile « Séries de vos applis » atteinte", focus_text(S("shows_wallpaper"), scope="settingsPanel"))
    shot(f"{phase}-tuile")
    ok()
    shot(f"{phase}-apercu")
    key("BACK", pause=2)
    go_home()
    time.sleep(8)
    shot(f"{phase}-accueil")


def watch_next(title_, intent=None):
    now = int(time.time() * 1000)
    command = ("content insert --uri content://android.media.tv/watch_next_program --bind type:i:0 --bind watch_next_type:i:0"
               f" --bind title:s:{title_} --bind thumbnail_uri:s:http://10.0.2.2:8765/andes.jpg"
               f" --bind last_engagement_time_utc_millis:l:{now}")
    if intent:
        command += f" --bind intent_uri:s:'{intent}'"
    out = shell(command + " 2>&1", check=False)
    rows = shell("content query --uri content://android.media.tv/watch_next_program --projection title:package_name:intent_uri 2>&1", check=False)
    print(f"content insert: {out.strip()}\n{rows}", flush=True)
    return title_ in rows


def watch_clear():
    shell("content delete --uri content://android.media.tv/watch_next_program 2>&1", check=False)


def add_play():
    go_home()
    names = bar_list()
    if S("play_featured") in names:
        return True
    if not edit_bar(names[-1]):
        return False
    if not to_tray(S("play_featured")):
        shot("p5-play-absent-du-tiroir")
        key("BACK", pause=1)
        return False
    shot("p5-play-dans-le-tiroir")
    note(f"p5: tiroir : {texts(tree())[-6:]}")
    full = len(names) >= 5
    ok()
    ok()
    key("BACK", pause=1.5)
    note(f"p5: ajout de Play ({'échange' if full else 'ajout'}) : {bar_list()}")
    return S("play_featured") in bar_list()


def toast_record():
    """Plume's text toast, from the notification service: a system toast is not in uiautomator's window."""
    found = wait_for(lambda: [line.strip() for line in shell("dumpsys notification --noredact").splitlines()
                              if "ToastRecord{" in line and PKG in line], 5, 0.5)
    return found[0] if found else ""


def map_red_key():
    if not (open_settings() and open_row(S("section_remote_home")) and open_row(S("section_keys")) and open_row(S("key_add"))):
        return False
    shot("p5-touche-attente")
    wait_for(u.service_bound, 20)
    time.sleep(2)
    press(RED)
    time.sleep(2)
    shot("p5-touche-apprise")
    note(f"p5: touche apprise : page « {title()} »")
    if not open_row(S("key_short")):
        return False
    walk("08a2-actions")
    if not open_row(S("play_featured")):
        return False
    time.sleep(1)
    shot("p5-touche-reglee")
    go_home()
    return True


def p5_play():
    server = subprocess.Popen([sys.executable, "-I", "-m", "http.server", "8765", "--directory",
                               os.path.abspath(os.path.join(HERE, "..", "..", "screensaver"))], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
    try:
        play = S("play_featured")
        watch_clear()
        adb("logcat", "-c")
        choose_shows("p5-sans-contenu")
        go_home()
        check("p5: sans contenu, pas d'icône Play sur la barre", play not in bar_list(), str(bar_list()))
        if edit_bar(bar_list()[-1]):
            found = to_tray(play)
            shot("p5-sans-contenu-tiroir")
            note(f"p5: sans contenu, Play proposé dans le tiroir : {'oui' if found else 'non'}")
            key("BACK", pause=1)
        check("p5: touche rouge réglée sur « Lancer la série à l'affiche »", map_red_key())
        press(RED)
        record = toast_record()
        shot("p5-sans-contenu-touche")
        note(f"p5: sans contenu, toast de la touche réglée : {record!r} ; devant {front()}")
        check(f"p5: sans contenu, la touche affiche « {S('nothing_featured')} »",
              record and ("text=" not in record or S("nothing_featured") in record), record)
        check("p5: sans contenu, la touche ne fait rien de fâcheux (Plume reste devant)", plume_front(), front())
        u.check_no_crash("p5-sans-contenu")

        # A show without a link: Play is on the bar and says there is nothing to play.
        published = watch_next("SerieSansLien")
        check("p5: carte Watch Next factice publiée (sans lien)", published)
        if not published:
            return
        choose_shows("p5-sans-lien")
        go_home()
        shown = wait_for(lambda: has(S("featured_now", "SerieSansLien")), 40, 5)
        shot("p5-sans-lien-a-laffiche")
        check("p5: la série factice est à l'affiche", shown, str(texts(tree())[:12]))
        if not check("p5: icône Play ajoutée à la barre", add_play(), str(bar_list())):
            return
        shot("p5-play-sur-la-barre")
        if check("p5: icône Play sélectionnée", focus_top(play)):
            ok()
            root = tree()
            shot("p5-sans-lien-play")
            check("p5: sans lien à lancer, message « Aucune série à l'affiche »", S("nothing_featured") in texts(root), str(texts(root)[-5:]))
            check("p5: Plume reste devant", plume_front(), front())

        watch_clear()
        check("p5: carte Watch Next factice publiée (avec lien)",
              watch_next("SerieAvecLien", "intent:#Intent;action=android.settings.DATE_SETTINGS;end"))
        choose_shows("p5-avec-lien")
        go_home()
        shown = wait_for(lambda: has(S("featured_now", "SerieAvecLien")), 40, 5)
        shot("p5-avec-lien-a-laffiche")
        check("p5: la série avec lien est à l'affiche", shown, str(texts(tree())[:12]))
        if add_play() and focus_top(play):
            ok()
            check("p5: Play lance la carte (écran Date et heure)", wait_for(settings_front, 15), front())
            time.sleep(2)
            shot("p5-play-lance")
            key("BACK", pause=2)
        else:
            check("p5: icône Play toujours là avec le lien", False, str(bar_list()))
        launch_other("com.google.android.youtube.tv")
        before = front()
        check("p5: une autre appli est devant", before and not before.startswith((PKG + "/", "com.android.tv.settings/")), before)
        press(RED)
        check("p5: la touche réglée lance la carte depuis une autre appli", wait_for(settings_front, 15), f"{before} -> {front()}")
        shot("p5-touche-lance")
        home_from_app()
    finally:
        server.terminate()
        go_home()


# ---------- the touch mode experiment: the only tap ----------

def p9_touch():
    go_home()
    key("DPAD_RIGHT", "DPAD_LEFT", pause=1)
    shot("p9-01-telecommande")
    note(f"p9: avant le toucher : mode tactile {touch_mode()} ; {focus_info()}")
    shell("input tap 960 500")
    time.sleep(2)
    shot("p9-02-apres-un-toucher")
    note(f"p9: après un input tap : mode tactile {touch_mode()} ; {focus_info()}")
    key("DPAD_RIGHT", pause=1.5)
    shot("p9-03-apres-droite")
    note(f"p9: après Droite : mode tactile {touch_mode()} ; {focus_info()}")


NAME = ""


def main():
    global NAME
    if sys.argv[1:] == ["--selftest"]:
        return selftest()
    old_apk, new_apk, _, new_code, NAME, u.OUT = sys.argv[1:7]
    os.makedirs(u.OUT, exist_ok=True)
    res = os.environ["RES_DIR"]
    FR.update(load_strings(os.path.join(res, "values-fr")))
    EN.update(load_strings(os.path.join(res, "values")))
    u.SERVICE_LABEL = FR["home_service_label"]  # dumpsys names the bound service in the device's language
    only = [s for s in os.environ.get("SECTIONS", "").split(",") if s]
    parts = [("p1", p1_focus), ("p3", lambda: p3_memory(new_apk)), ("p2", p2_settings), ("p4", p4_battery),
             ("p7", p7_bar), ("p6", p6_tiles), ("p5", p5_play), ("p9", p9_touch)]
    try:
        setup(old_apk, new_apk, int(new_code))
        for name, part in parts:
            if only and name not in only:
                continue
            print(f"\n========== {name} ==========", flush=True)
            started = time.time()
            try:
                part()
            except Exception as e:
                traceback.print_exc()
                check(f"{name}: la section va jusqu'au bout", False, repr(e))
                try:
                    shot(f"{name}-echec")
                except Exception:
                    pass
            u.check_no_crash(f"{name}-fin")
            print(f"---------- {name} : {time.time() - started:.0f} s", flush=True)
    except Exception as e:
        traceback.print_exc()
        check("le scénario va jusqu'au bout", False, repr(e))
        shot("echec")
        u.save("logcat-echec.txt", adb("logcat", "-d", "-v", "threadtime"))
    failed = [n for n, passed in u.RESULTS if not passed]
    summary = "".join(f"{'PASS' if passed else 'FAIL'}  {n}\n" for n, passed in u.RESULTS)
    summary += f"{len(u.RESULTS) - len(failed)}/{len(u.RESULTS)} vérifications réussies\n"
    u.save("resultats.txt", summary)
    print("\n===== Résultats =====\n" + summary, flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write("```\n" + summary + "```\n")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
