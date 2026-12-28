package com.mcgillij.dorf

import android.content.Context
import android.content.pm.PackageManager
import android.content.res.Configuration
import android.view.LayoutInflater
import android.view.View
import android.widget.LinearLayout
import java.util.Locale
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35])
class LayoutConfigTest {
    @Before
    fun isolateFromLocalBuildServer() {
        RuntimeEnvironment.getApplication()
            .getSharedPreferences("dorf", Context.MODE_PRIVATE)
            .edit().putString("server_url", "").commit()
    }

    @Test
    @Config(qualifiers = "sw600dp")
    fun `tablet width inflates the two pane layout`() {
        val store = PetStore(RuntimeEnvironment.getApplication(), defaultUrl = "")
        val server = Server.fromInput("https://tablet.example")
        store.saveServer(server)
        store.saveCapabilities(server.url, ServerCapabilities.FALLBACK)
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            val root = activity.findViewById<View>(R.id.screen)
            assertTrue(root is LinearLayout)
            assertEquals(LinearLayout.HORIZONTAL, (root as LinearLayout).orientation)
            assertNotNull(activity.findViewById<View>(R.id.prompt))
            assertNotNull(activity.findViewById<View>(R.id.answer))
            assertTrue(activity.resources.configuration.smallestScreenWidthDp >= 600)
        }
    }

    @Test
    fun `phone width stays single column`() {
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            assertTrue(activity.findViewById<View>(R.id.screen) is android.widget.ScrollView)
        }
    }

    @Test
    fun `rtl locale and large font scale inflate the screen`() {
        val base = RuntimeEnvironment.getApplication()
        val configuration = Configuration(base.resources.configuration)
        val arabic = Locale("ar")
        configuration.setLocale(arabic)
        configuration.setLayoutDirection(arabic)
        configuration.fontScale = 2.0f
        val scaled = base.createConfigurationContext(configuration)
        val view = LayoutInflater.from(scaled).inflate(R.layout.activity_main, null)
        assertNotNull(view.findViewById(R.id.prompt))
        assertNotNull(view.findViewById(R.id.answer))
        assertEquals(View.LAYOUT_DIRECTION_RTL, scaled.resources.configuration.layoutDirection)
        assertEquals(2.0f, scaled.resources.configuration.fontScale, 0.01f)
    }

    @Test
    fun `manifest declares notification microphone foreground and shortcut metadata`() {
        val context = RuntimeEnvironment.getApplication()
        val packageInfo = context.packageManager.getPackageInfo(
            context.packageName, PackageManager.GET_PERMISSIONS
        )
        val permissions = packageInfo.requestedPermissions?.toSet().orEmpty()
        assertTrue("android.permission.RECORD_AUDIO" in permissions)
        assertTrue("android.permission.POST_NOTIFICATIONS" in permissions)
        assertTrue("android.permission.FOREGROUND_SERVICE" in permissions)
        assertTrue("android.permission.FOREGROUND_SERVICE_DATA_SYNC" in permissions)
        assertTrue("android.permission.CAMERA" in permissions)
        assertTrue("android.permission.FOREGROUND_SERVICE_MEDIA_PLAYBACK" in permissions)
        val shortcuts = context.resources.getXml(R.xml.shortcuts)
        var count = 0
        var event = shortcuts.eventType
        while (event != org.xmlpull.v1.XmlPullParser.END_DOCUMENT) {
            if (event == org.xmlpull.v1.XmlPullParser.START_TAG && shortcuts.name == "shortcut") count++
            event = shortcuts.next()
        }
        assertTrue(count >= 2)
    }
}
