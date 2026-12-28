package com.mcgillij.dorf

import android.content.Context
import android.content.res.Configuration

internal enum class AppearanceMode(val storage: String, val labelRes: Int) {
    SYSTEM("system", R.string.appearance_system),
    LIGHT("light", R.string.appearance_light),
    DARK("dark", R.string.appearance_dark);

    fun next(): AppearanceMode = when (this) {
        SYSTEM -> LIGHT
        LIGHT -> DARK
        DARK -> SYSTEM
    }

    companion object {
        fun fromStorage(value: String?): AppearanceMode =
            entries.firstOrNull { it.storage.equals(value, ignoreCase = true) } ?: SYSTEM

        /** Applies an explicit light/dark override before the Activity loads resources. */
        fun wrap(base: Context): Context {
            val stored = base.getSharedPreferences(PREFERENCES, Context.MODE_PRIVATE)
                .getString(KEY, null)
            val mode = fromStorage(stored)
            if (mode == SYSTEM) return base
            val configuration = Configuration(base.resources.configuration)
            val night = if (mode == DARK) Configuration.UI_MODE_NIGHT_YES else Configuration.UI_MODE_NIGHT_NO
            configuration.uiMode = (configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK.inv()) or night
            return base.createConfigurationContext(configuration)
        }

        const val PREFERENCES = "dorf"
        const val KEY = "appearance"
    }
}
