package com.mcgillij.dorf

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

internal class PetStore(context: Context) {
    private val preferences = context.getSharedPreferences("dorf", Context.MODE_PRIVATE)
    var draft: String
        get() = preferences.getString("draft", "").orEmpty()
        set(value) { preferences.edit().putString("draft", value).apply() }
    var muted: Boolean
        get() = preferences.getBoolean("muted", false)
        set(value) { preferences.edit().putBoolean("muted", value).apply() }

    val serverUrl: String get() = preferences.getString("server_url", "").orEmpty()

    fun server(): Server? {
        val url = serverUrl
        val token = preferences.getString("token", null) ?: return null
        val iv = preferences.getString("token_iv", null) ?: return null
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE, key(), GCMParameterSpec(128, decode(iv)))
        return Server.fromInput(url, String(cipher.doFinal(decode(token)), Charsets.UTF_8))
    }

    fun saveServer(server: Server): Boolean {
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, key())
        val editor = preferences.edit()
            .putString("server_url", server.url)
            .putString("token_iv", Base64.encodeToString(cipher.iv, Base64.NO_WRAP))
            .putString("token", Base64.encodeToString(
                cipher.doFinal(server.token.toByteArray(Charsets.UTF_8)), Base64.NO_WRAP,
            ))
        if (serverUrl != server.url) editor.remove("pending").remove("answer_text").remove("answer_id")
        return editor.commit()
    }

    fun pending(): PendingRequest? = runCatching {
        preferences.getString("pending", null)?.let(PendingRequest::decode)
    }.getOrNull()

    fun savePending(request: PendingRequest): Boolean = preferences.edit()
        .putString("pending", request.encode())
        .commit()

    fun answer(): Answer? {
        val id = preferences.getString("answer_id", null) ?: return null
        if (!id.matches(DorfApi.REQUEST_ID)) return null
        return Answer(id, preferences.getString("answer_text", "").orEmpty())
    }

    fun saveAnswer(answer: Answer): Boolean = preferences.edit()
        .putString("answer_text", answer.text)
        .putString("answer_id", answer.id)
        .remove("pending")
        .commit()

    private fun key(): SecretKey {
        val keystore = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        return (keystore.getKey(KEY_ALIAS, null) as? SecretKey)
            ?: KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore").run {
                init(KeyGenParameterSpec.Builder(
                    KEY_ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
                ).setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                    .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                    .setKeySize(256)
                    .build())
                generateKey()
            }
    }

    private fun decode(value: String): ByteArray = Base64.decode(value, Base64.NO_WRAP)

    companion object {
        private const val KEY_ALIAS = "dorf-pet-api-token"
    }
}
