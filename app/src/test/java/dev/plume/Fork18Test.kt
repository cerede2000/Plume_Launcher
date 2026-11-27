package dev.plume

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class Fork18Test {
    @get:Rule val files = TemporaryFolder()

    private fun migrated(vararg saved: Pair<String, Any?>) = RemapTest.FakePrefs().also {
        it.values.putAll(saved)
        migrateFork18(it, files.root)
    }.values

    @Test fun theOldWallpapersAreCopiedAsideAndTheLanguagePacksDeleted() {
        val lang = listOf("lang-fr.txt", "lang-fr.etag", "lang-index.txt").map { files.newFile(it) }
        val kept = files.newFile("bing.jpg")
        val p = migrated("wp_light" to "file:Photo 1.jpg", "wp_dark" to "bing", "lang" to "fr", "stop_on" to setOf("a.b"),
            "fork_migrated" to true, "fork_migrated2" to true)
        assertEquals("file:Photo 1.jpg", p["wp_light_16"])
        assertEquals("bing", p["wp_dark_16"])
        assertEquals("file:Photo 1.jpg", p["wp_light"])
        assertEquals(setOf("a.b"), p["stop_on"])
        assertEquals(true, p["fork18_migrated"])
        assertFalse(lang.any { it.exists() })
        assertTrue(kept.exists())
    }

    @Test fun theForksOldBuiltInPictureBecomesTheBingOne() {
        val unset = migrated("fork_migrated" to true, "fork_migrated2" to true)
        assertEquals(Bing.CHOICE, unset["wp_light"])
        assertEquals(Bing.CHOICE, unset["wp_dark"])
        val chosen = migrated("wp_light" to "res:Rockies (dusk)", "wp_dark" to "res:Rockies (day)", "fork_migrated2" to true)
        assertEquals(Bing.CHOICE, chosen["wp_light"])
        assertEquals(Bing.CHOICE, chosen["wp_dark"])
        assertEquals("res:Rockies (dusk)", chosen["wp_light_16"])
        val own = migrated("wp_light" to "plain:Soft white", "wp_dark" to "res:Rockies (dusk)", "fork_migrated2" to true)
        assertEquals("plain:Soft white", own["wp_light"])
        assertEquals(Bing.CHOICE, own["wp_dark"])
    }

    @Test fun anUpdateFoundByTheOldBuildIsForgotten() {
        val p = migrated("fork_migrated2" to true, "upd_ver" to "1.9", "upd_time" to 5L)
        assertFalse("upd_ver" in p)
        assertFalse("upd_time" in p)
    }

    @Test fun runsOnlyOnce() {
        val p = migrated("fork18_migrated" to true, "wp_light" to "bing")
        assertFalse("wp_light_16" in p)
    }

    @Test fun missingValuesAndOtherTypesAreSkipped() {
        assertEquals(mapOf<String, Any?>("fork18_migrated" to true), migrated())
        val p = migrated("wp_light" to 3, "wp_dark" to setOf("x"), "top_order" to 1, "top_hidden" to "power", "ch_on" to "x", "cards_mode" to 2)
        assertFalse("wp_light_16" in p)
        assertFalse("wp_dark_16" in p)
        assertEquals("wifi,sources,apps,system,plume", p["top_bar"])
        assertFalse("ch_flip" in p)
        assertFalse("cards_rows" in p)
    }

    @Test fun aBuildOlderThanTheForksOwnMigrationKeepsItsSettings() {
        val p = migrated("top_order" to "android,wifi", "top_hidden" to setOf("apps"), "cards_mode" to "one",
            "ch_on" to setOf("a/Continue Watching", "b/On Deck"), "cards_src" to "cw")
        assertEquals("system,wifi,sources,plume,power", p["top_bar"])
        assertEquals(ShowRows.BY_TITLE, p["cards_rows"])
        assertEquals(setOf("b/On Deck"), p["ch_flip"])
        assertEquals(MainActivity.WATCH_NEXT, p["cards_src"])
    }
}
