package dev.plume

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.AccessibilityServiceInfo
import android.app.ActivityManager
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.ApplicationInfo
import android.content.res.Resources
import android.graphics.Bitmap
import android.graphics.Color
import android.graphics.PixelFormat
import android.net.Uri
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.Settings
import android.view.Display
import android.view.Gravity
import android.view.KeyEvent
import android.view.View
import android.view.WindowManager
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView

/**
 * Google TV's launcher has to stay enabled (disabling it boot-loops the TV), so we take the Home key before
 * the system sees it and open our home directly; Google TV never flashes up. Holding Home still opens the
 * Google TV dashboard. Covering Google TV whenever it shows stays as the fallback for anything else that
 * opens it (e.g. Back out of the last app). On Fire TV that cover is the only way: Fire OS keeps Home to itself.
 */
class HomeOverride : AccessibilityService() {
    override fun onServiceConnected() {
        running = this
        applyKeyFilter()
        loadHomes()
        if (!listening) {
            listening = true
            registerReceiver(packageReceiver, IntentFilter().apply {
                addAction(Intent.ACTION_PACKAGE_ADDED)
                addAction(Intent.ACTION_PACKAGE_REMOVED)
                addAction(Intent.ACTION_PACKAGE_CHANGED)
                addDataScheme("package")
            })
        }
        HomeAlarm.engage(this)
    }

    /**
     * Seeing keys costs volume its hold on TVs: Android acts on Volume before any service sees it and the key never
     * repeats. Smooth volume turns key filtering off unless window previews or remote keys need it.
     * Home is then caught by the window watcher below, which shows the TV's own home for about a second.
     * Fire OS never passes remote keys to us, so there filtering is always off. While Cue's pill shows over an app,
     * filtering is on, so Up can open it. While the Memory cover is up it is always on, so no key goes through it.
     */
    fun applyKeyFilter() {
        val filter = stopping || !fireTv(this) && (!getSharedPreferences("home", MODE_PRIVATE).getBoolean("smooth_volume", false) ||
            (Build.VERSION.SDK_INT >= 30 && previewsEnabled()) || Remap.all(this).isNotEmpty() || Remap.learn != null ||
            CueOverlay.peeking)
        val flag = AccessibilityServiceInfo.FLAG_REQUEST_FILTER_KEY_EVENTS
        serviceInfo = serviceInfo.apply { flags = if (filter) flags or flag else flags and flag.inv() }
    }

    /** Turned off, from Plume's switch or Android's Accessibility settings: the app mustn't turn it back on. */
    override fun onUnbind(intent: Intent?): Boolean {
        running = null
        handler.removeCallbacks(jump)
        pendingHome = null
        handler.removeCallbacks(finishCapture)
        RecentPreviews.trim() // the saved pictures stay for the next time the service runs
        HomeAlarm.release(this)
        if (listening) {
            listening = false
            unregisterReceiver(packageReceiver)
        }
        getSharedPreferences("home", MODE_PRIVATE).edit().putBoolean("home_off", true).apply()
        return super.onUnbind(intent)
    }

    override fun onKeyEvent(e: KeyEvent): Boolean {
        if (packageManager.getApplicationInfo(packageName, 0).flags and ApplicationInfo.FLAG_SUSPENDED != 0) return false
        if (stopping) { // the cover is up: no key reaches Settings behind it; Back or Home cancels, twice leaves at once
            if ((e.keyCode == KeyEvent.KEYCODE_BACK || e.keyCode == KeyEvent.KEYCODE_HOME) && e.action == KeyEvent.ACTION_UP) {
                if (cancelled) giveUp.run() else cancelled = true
            }
            return true
        }
        if (CueOverlay.key(e)) return true // Up while Cue's pill shows over an app opens it
        if (e.keyCode != KeyEvent.KEYCODE_HOME) { homePress.reset(); return remap(e) }
        // Decided on release, by how long it was held: this TV's remote doesn't reliably send key repeats.
        if (e.action == KeyEvent.ACTION_UP && !e.isCanceled) {
            if (e.eventTime - e.downTime < LONG_PRESS_MS) {
                if (homePress.released(e.eventTime)) {
                    val capture = pendingHome
                    if (capture == null) goHome(recents = true) else capture.recents = true
                } else requestHome(recents = false)
            } else {
                homePress.reset()
                performGlobalAction(GLOBAL_ACTION_NOTIFICATIONS)
            }
        }
        if (e.isCanceled) homePress.reset()
        return true
    }

    /** Keys the user changed in Plume settings (see [Remap]); any other key goes on to the system untouched. */
    private fun remap(e: KeyEvent): Boolean {
        if (Remap.kept(e)) return false
        val id = Remap.id(e)
        if (id == Remap.pending) { // the key just learned: its repeats and release never reach anyone
            if (e.action == KeyEvent.ACTION_UP) Remap.pending = null
            return true
        }
        Remap.learn?.let { learn ->
            if (e.action == KeyEvent.ACTION_DOWN && e.repeatCount == 0) {
                Remap.pending = id
                learn(e)
            }
            return true
        }
        val m = Remap.lookup(Remap.all(this), e.keyCode, e.scanCode) ?: return false
        // Decided on release, like Home: this TV's remote doesn't reliably send key repeats.
        if (e.action == KeyEvent.ACTION_UP && !e.isCanceled) {
            val action = if (e.eventTime - e.downTime >= LONG_PRESS_MS && m.long.isNotEmpty()) m.long else m.short
            if (action.isNotEmpty()) Remap.run(this, action)
        }
        return true
    }

    private val handler = Handler(Looper.getMainLooper())
    private val homePress = HomePress()
    private var lastForeground: String? = null
    private var foregroundApp: String? = null
    private class HomeCapture(val pkg: String, var recents: Boolean)
    private var pendingHome: HomeCapture? = null
    private val finishCapture = Runnable { pendingHome?.let(::finishHome) }
    private val watch by lazy { HomeWatch(fireTv(this)) { homes } }
    private var homes = emptyMap<String, Set<String>>()
    private var listening = false
    private val packageReceiver = object : BroadcastReceiver() {
        override fun onReceive(c: Context, i: Intent) = loadHomes()
    }
    private val jump = Runnable { watch.jumped(); goHome() }

    /** Plume (the home screen or a remote key) starts an activity: see [HomeWatch.launched]. */
    fun launched() = watch.launched(SystemClock.uptimeMillis())

    override fun startActivity(intent: Intent?) { launched(); super.startActivity(intent) }

    override fun onAccessibilityEvent(e: AccessibilityEvent) {
        if (e.eventType != AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED) return
        val pkg = e.packageName?.toString() ?: return
        if (pkg != lastForeground) {
            lastForeground = pkg
            foregroundApp = pkg.takeIf {
                it != packageName && it !in homes && it != "android" && it != "com.android.systemui" &&
                    (packageManager.getLeanbackLaunchIntentForPackage(it) ?: packageManager.getLaunchIntentForPackage(it)) != null
            }
            if (foregroundApp != null) {
                getSharedPreferences("home", MODE_PRIVATE).edit().putLong("t_$pkg", System.currentTimeMillis()).apply()
            }
        }
        val after = watch.opened(pkg, e.className?.toString(), SystemClock.uptimeMillis())
        if (after == HomeWatch.KEEP) return // the waiting jump stays
        handler.removeCallbacks(jump) // any other window opening means Home wasn't where we were going
        after?.let { handler.postDelayed(jump, it) }
    }

    fun openRecentApps() = requestHome(recents = true)

    private fun previewsEnabled() = getSharedPreferences("home", MODE_PRIVATE).getBoolean(RECENT_PREVIEWS, false)

    private fun requestHome(recents: Boolean) {
        pendingHome?.let { it.recents = recents; return }
        val pkg = foregroundApp
        if (Build.VERSION.SDK_INT < 30 || pkg == null || !previewsEnabled()) {
            goHome(recents)
            return
        }
        val capture = HomeCapture(pkg, recents)
        pendingHome = capture
        RecentPreviews.remove(this, pkg) // an old screen is wrong once the app moved on; a failed capture shows the app's art
        handler.postDelayed(finishCapture, 220)
        try {
            takeScreenshot(Display.DEFAULT_DISPLAY, mainExecutor, object : TakeScreenshotCallback {
                override fun onSuccess(result: ScreenshotResult) {
                    try {
                        result.hardwareBuffer.use { buffer ->
                            if (pendingHome !== capture || lastForeground != capture.pkg || !previewsEnabled()) return@use
                            val source = Bitmap.wrapHardwareBuffer(buffer, result.colorSpace) ?: return@use
                            val readable = try {
                                source.copy(Bitmap.Config.ARGB_8888, false)
                            } finally { source.recycle() } ?: return@use
                            // The selected window is ~45% of the screen: half the screen keeps it sharp (exactly
                            // 2x down from a 1080p capture, so the filter stays clean).
                            val width = minOf(readable.width / 2, 1280).coerceAtLeast(minOf(640, readable.width))
                            val height = (readable.height * width / readable.width).coerceAtLeast(1)
                            val preview = Bitmap.createScaledBitmap(readable, width, height, true)
                            if (preview !== readable) readable.recycle()
                            if (hasPreviewContent(preview)) RecentPreviews.put(this@HomeOverride, capture.pkg, preview) else preview.recycle()
                        }
                    } catch (_: RuntimeException) {
                        // A capture failure must not prevent Home from opening.
                    } catch (_: OutOfMemoryError) {
                        RecentPreviews.trim()
                    } finally {
                        finishHome(capture)
                    }
                }

                override fun onFailure(errorCode: Int) = finishHome(capture)
            })
        } catch (_: SecurityException) {
            finishHome(capture)
        }
    }

    private fun finishHome(capture: HomeCapture) {
        if (pendingHome !== capture) return
        pendingHome = null
        handler.removeCallbacks(finishCapture)
        goHome(capture.recents)
    }

    private fun hasPreviewContent(bitmap: Bitmap): Boolean {
        // shortcut: sample the center for blacked-out captures, use window capture if the minimum SDK reaches 34.
        for (y in 2..6) for (x in 2..6) {
            val color = bitmap.getPixel((bitmap.width - 1) * x / 8, (bitmap.height - 1) * y / 8)
            if (maxOf(Color.red(color), Color.green(color), Color.blue(color)) > 16) return true
        }
        return false
    }

    /** The stock launchers' home screens, asked of the system when the service starts and when a package changes. */
    private fun loadHomes() {
        val home = Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_HOME)
        homes = stockHomes(packageManager.queryIntentActivities(home, 0).map {
            val a = it.activityInfo
            HomeEntry(a.packageName, a.name, a.targetActivity)
        })
    }

    // Marked as Home so the setup check can tell it from Plume being opened from the apps list.
    private fun goHome(recents: Boolean = false) {
        if (packageManager.getApplicationInfo(packageName, 0).flags and ApplicationInfo.FLAG_SUSPENDED != 0) return
        val home = Intent(this, MainActivity::class.java).setAction(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_HOME)
            .putExtra(Remap.OPEN_RECENT_APPS, recents).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        if (!HomeAlarm.start(this, home)) super.startActivity(home)
    }

    override fun onInterrupt() {}

    // ---------- Memory: ending other apps (see Stop) ----------
    // Android 14 lets an app end only itself, so this does what a person would: opens the app's page in Settings,
    // taps Force stop, then OK. A black cover over it all hides the pages going by and shows the progress.

    private var stopping = false
    private var cancelled = false
    private val stopHandler = Handler(Looper.getMainLooper()) // its own, so the cover takes the whole run with it
    private val giveUp = Runnable { // the run is stuck, or the user won't wait
        goHome()
        hideCover()
    }
    private var cover: View? = null
    private var coverTitle: TextView? = null
    private var coverLine: TextView? = null
    private var coverBar: ProgressBar? = null

    /** The service can read Settings' screens only once the user has (re)enabled it with that capability. */
    fun canTap() = (serviceInfo?.capabilities ?: 0) and AccessibilityServiceInfo.CAPABILITY_CAN_RETRIEVE_WINDOW_CONTENT != 0

    private fun freeKb() = ActivityManager.MemoryInfo().also { getSystemService(ActivityManager::class.java).getMemoryInfo(it) }.availMem / 1024

    private fun label(pkg: String) = try {
        packageManager.getApplicationLabel(packageManager.getApplicationInfo(pkg, 0)).toString()
    } catch (e: Exception) {
        pkg
    }

    private fun showCover() {
        val d = resources.displayMetrics.density
        val title = TextView(this).apply {
            textSize = 26f
            setTextColor(Color.WHITE)
            gravity = Gravity.CENTER
            text = getString(R.string.freeing_memory)
        }
        val line = TextView(this).apply {
            textSize = 16f
            setTextColor(0xFFB0B4BA.toInt())
            gravity = Gravity.CENTER
            setPadding(0, (12 * d).toInt(), 0, (18 * d).toInt())
        }
        val bar = ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal)
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            addView(title)
            addView(line)
            addView(bar, LinearLayout.LayoutParams((360 * d).toInt(), (6 * d).toInt()))
        }
        val root = FrameLayout(this).apply {
            setBackgroundColor(0xFA000000.toInt())
            addView(box, FrameLayout.LayoutParams(FrameLayout.LayoutParams.WRAP_CONTENT, FrameLayout.LayoutParams.WRAP_CONTENT, Gravity.CENTER))
        }
        val lp = WindowManager.LayoutParams(
            WindowManager.LayoutParams.MATCH_PARENT, WindowManager.LayoutParams.MATCH_PARENT,
            WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN or WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS,
            PixelFormat.TRANSLUCENT,
        )
        getSystemService(WindowManager::class.java).addView(root, lp)
        cover = root
        coverTitle = title
        coverLine = line
        coverBar = bar
    }

    private fun hideCover() {
        stopHandler.removeCallbacksAndMessages(null)
        try {
            cover?.let { getSystemService(WindowManager::class.java).removeView(it) }
        } catch (_: IllegalArgumentException) {
            // already gone with the service's windows
        }
        cover = null
        stopping = false
        if (running === this) applyKeyFilter()
    }

    /** No step of a run takes this long: past it the cover goes. */
    private fun watchStop() {
        stopHandler.removeCallbacks(giveUp)
        stopHandler.postDelayed(giveUp, STOP_STEP_MAX_MS)
    }

    /** Ends each of [pkgs], showing the progress; at the end, how many Mb that freed. Back or Home on the remote cancels. */
    fun stopApps(pkgs: List<String>) {
        if (stopping || pkgs.isEmpty()) return
        cancelled = false
        // Settings itself goes last: ending it kills the pages the others need.
        val settings = packageManager.resolveActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.fromParts("package", packageName, null)), 0)?.activityInfo?.packageName
        val order = pkgs.sortedBy { it == settings }
        val before = freeKb()
        var ended = 0
        showCover()
        stopping = true
        applyKeyFilter()
        coverBar?.max = pkgs.size
        fun finish() {
            watchStop()
            goHome()
            coverLine?.text = ""
            stopHandler.postDelayed({ // what an ended app gives back shows a moment later
                val freed = ((freeKb() - before) / 1024).coerceAtLeast(0)
                coverTitle?.text = if (ended == 0) getString(R.string.freed_none) else resources.getQuantityString(R.plurals.freed_result, ended, ended, freed)
                coverBar?.progress = pkgs.size
                stopHandler.postDelayed({ hideCover() }, 3000)
            }, 2500)
        }
        fun step(i: Int) {
            if (cancelled || i >= pkgs.size) return finish()
            watchStop()
            coverLine?.text = "${i + 1} / ${pkgs.size} · ${label(order[i])}"
            coverBar?.progress = i
            endOne(order[i]) { ok ->
                if (ok) ended++
                step(i + 1)
            }
        }
        step(0)
    }

    /** The texts Settings itself shows, in the TV's language: read from its own resources. */
    private fun texts(pkg: String, vararg names: String): List<String> = try {
        val r = packageManager.getResourcesForApplication(pkg)
        names.mapNotNull { n -> r.getIdentifier(n, "string", pkg).takeIf { it != 0 }?.let { r.getString(it) } }
    } catch (e: Exception) {
        emptyList()
    }

    private fun endOne(pkg: String, done: (Boolean) -> Unit) {
        val page = Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.fromParts("package", pkg, null))
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK or Intent.FLAG_ACTIVITY_NO_ANIMATION or Intent.FLAG_ACTIVITY_EXCLUDE_FROM_RECENTS)
        val settings = packageManager.resolveActivity(page, 0)?.activityInfo?.packageName ?: return done(false)
        val stop = texts(settings, "device_apps_app_management_force_stop", "force_stop") + "Force stop"
        val ok = texts(settings, "ok", "okay") + Resources.getSystem().getString(android.R.string.ok) + "OK"
        try {
            startActivity(page)
        } catch (e: Exception) {
            return done(false)
        }
        val names = listOf(label(pkg), pkg)
        poll(34, 150, { tap(settings, stop, names) }) { clicked ->
            if (clicked != true) return@poll done(false)
            poll(20, 150, { tap(settings, ok) }) { confirmed -> stopHandler.postDelayed({ done(confirmed == true) }, 700) }
        }
    }

    /** Tries [attempt] every [gap] ms: null means not there yet, anything else ends it. */
    private fun poll(tries: Int, gap: Long, attempt: () -> Boolean?, then: (Boolean?) -> Unit) {
        if (cancelled) return then(false)
        val r = attempt()
        if (r != null) return then(r)
        if (tries <= 1) return then(null)
        stopHandler.postDelayed({ poll(tries - 1, gap, attempt, then) }, gap)
    }

    /**
     * Taps the control whose text is exactly one of [texts] in the window of [pkg]: true tapped, false disabled, null not there.
     * With [page], nothing is touched until the window also shows exactly one of those: the page before may still be up.
     */
    private fun tap(pkg: String, texts: Collection<String>, page: List<String>? = null): Boolean? {
        val root = rootInActiveWindow?.takeIf { it.packageName == pkg } ?: return null
        fun exact(t: String) = root.findAccessibilityNodeInfosByText(t).filter { it.text?.toString()?.trim().equals(t.trim(), ignoreCase = true) }
        if (page != null && page.all { exact(it).isEmpty() }) return null
        for (t in texts) for (n in exact(t)) {
            var x: AccessibilityNodeInfo? = n
            while (x != null && !x.isClickable) x = x.parent
            if (x == null) continue
            return x.isEnabled && x.performAction(AccessibilityNodeInfo.ACTION_CLICK)
        }
        return null
    }

    companion object {
        /** The bound service, so Plume's switch can turn it off without any permission. */
        var running: HomeOverride? = null
            private set
        private const val LONG_PRESS_MS = 500L
        private const val STOP_STEP_MAX_MS = 20_000L // one app takes under 10 s when every wait runs out
        const val RECENT_PREVIEWS = "recent_window_previews"

        /** Fire OS keeps Amazon's home and ignores the home role; Plume can only cover it (see [HomeWatch]). */
        fun fireTv(c: Context) = c.packageManager.hasSystemFeature("amazon.hardware.fire_tv")
    }
}
