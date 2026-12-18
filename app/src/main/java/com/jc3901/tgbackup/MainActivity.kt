package com.jc3901.tgbackup

import android.Manifest
import android.annotation.SuppressLint
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.text.Editable
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.TextWatcher
import android.text.style.ForegroundColorSpan
import android.text.style.RelativeSizeSpan
import android.widget.LinearLayout
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import com.google.android.material.checkbox.MaterialCheckBox
import com.google.android.material.chip.ChipGroup
import com.google.android.material.materialswitch.MaterialSwitch
import com.google.android.material.slider.Slider
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.Executors

class MainActivity : AppCompatActivity() {

    private val bg = Executors.newSingleThreadExecutor()

    private lateinit var apiId: EditText
    private lateinit var apiHash: EditText
    private lateinit var phone: EditText
    private lateinit var code: EditText
    private lateinit var password: EditText
    private lateinit var channels: EditText
    private lateinit var live: MaterialSwitch
    private lateinit var parallel: Slider
    private lateinit var loginState: TextView
    private lateinit var status: TextView
    private lateinit var btnSync: Button
    private var loggedIn = false

    /** One row in the group picker. */
    private data class Chat(val id: String, val title: String, val kind: String, val members: Int?, val files: Int)
    private var chats: List<Chat> = emptyList()
    private val selected = mutableSetOf<String>()
    private lateinit var chatList: LinearLayout
    private lateinit var chatsInfo: TextView
    private lateinit var chatSearch: EditText
    private lateinit var chatFilter: ChipGroup

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        apiId = findViewById(R.id.apiId)
        apiHash = findViewById(R.id.apiHash)
        phone = findViewById(R.id.phone)
        code = findViewById(R.id.code)
        password = findViewById(R.id.password)
        channels = findViewById(R.id.channels)
        live = findViewById(R.id.live)
        parallel = findViewById(R.id.parallel)
        loginState = findViewById(R.id.loginState)
        status = findViewById(R.id.status)
        btnSync = findViewById(R.id.btnSync)
        chatList = findViewById(R.id.chatList)
        chatsInfo = findViewById(R.id.chatsInfo)
        chatSearch = findViewById(R.id.chatSearch)
        chatFilter = findViewById(R.id.chatFilter)

        val p = Tg.prefs(this)
        apiId.setText(p.getString("api_id", ""))
        apiHash.setText(p.getString("api_hash", ""))
        phone.setText(p.getString("phone", ""))
        channels.setText(p.getString("channels", ""))
        live.isChecked = p.getBoolean("live", true)
        val parallelLabel = findViewById<TextView>(R.id.parallelLabel)
        parallel.value = p.getInt("parallel", 3).coerceIn(1, 8).toFloat()
        parallelLabel.text = "Files at once: ${parallel.value.toInt()}"
        parallel.addOnChangeListener { _, v, _ ->
            parallelLabel.text = "Files at once: ${v.toInt()}" + if (StatusBus.running) " (applies next start)" else ""
            saveFields()
        }
        selected += Tg.selectedIds(this)
        chats = parseChats(p.getString("chats_cache", "[]") ?: "[]")
        findViewById<Button>(R.id.btnRefreshChats).setOnClickListener { loadChats() }
        chatFilter.setOnCheckedStateChangeListener { _, _ -> renderChats() }
        chatSearch.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
            override fun onTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
            override fun afterTextChanged(s: Editable?) = renderChats()
        })
        findViewById<TextView>(R.id.folder).text =
            "Saved to: ${Tg.backupRoot(this).absolutePath}\n(Photos & videos also show up in your Gallery.)"

        findViewById<Button>(R.id.btnOpenKeysSite).setOnClickListener {
            startActivity(Intent(Intent.ACTION_VIEW, Uri.parse("https://my.telegram.org/apps")))
        }
        findViewById<Button>(R.id.btnSendCode).setOnClickListener { sendCode() }
        findViewById<Button>(R.id.btnLogin).setOnClickListener { login() }
        findViewById<Button>(R.id.btnLogout).setOnClickListener { logout() }
        findViewById<Button>(R.id.btnBattery).setOnClickListener { askBattery() }
        btnSync.setOnClickListener { toggleSync() }

        if (Build.VERSION.SDK_INT >= 33 &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), 1)

        if (!p.getString("api_id", "").isNullOrBlank()) checkLogin()
    }

    override fun onResume() {
        super.onResume()
        StatusBus.onChange = { s -> runOnUiThread { status.text = s; refreshSyncButton() } }
        status.text = StatusBus.last
        refreshSyncButton()
    }

    override fun onPause() {
        super.onPause()
        StatusBus.onChange = null
        saveFields()
    }

    private fun saveFields() {
        Tg.prefs(this).edit()
            .putString("api_id", apiId.text.toString().trim())
            .putString("api_hash", apiHash.text.toString().trim())
            .putString("phone", phone.text.toString().trim())
            .putString("channels", channels.text.toString())
            .putBoolean("live", live.isChecked)
            .putInt("parallel", parallel.value.toInt())
            .putStringSet("selected_ids", selected.toSet())
            .apply()
    }

    /** Run Python work off the main thread, then show the result. */
    private fun <T> work(busy: String, job: () -> T, done: (T) -> Unit) {
        saveFields()
        loginState.text = busy
        bg.execute {
            val r = runCatching(job)
            runOnUiThread {
                r.onSuccess(done).onFailure {
                    loginState.text = "Problem: ${it.message?.substringAfterLast(": ") ?: it}"
                    toast(it.message ?: "Error")
                }
            }
        }
    }

    private fun checkLogin() = work("Connecting…", { if (Tg.init(this)) Tg.py().callAttr("me").toString() else null }) {
        setLoggedIn(it)
    }

    @SuppressLint("SetTextI18n")
    private fun setLoggedIn(name: String?) {
        loggedIn = name != null
        loginState.text = if (loggedIn) "✓ Logged in as $name" else "Not logged in"
        findViewById<View>(R.id.loginForm).visibility = if (loggedIn) View.GONE else View.VISIBLE
        findViewById<View>(R.id.btnLogout).visibility = if (loggedIn) View.VISIBLE else View.GONE
        findViewById<View>(R.id.cardKeys).visibility = if (loggedIn) View.GONE else View.VISIBLE
        findViewById<View>(R.id.cardChats).visibility = if (loggedIn) View.VISIBLE else View.GONE
        refreshSyncButton()
        if (loggedIn) {
            renderChats()   // show the saved list straight away…
            loadChats()     // …then fetch the up-to-date one
        }
    }

    // ---------------- group picker ----------------

    private fun parseChats(json: String): List<Chat> = runCatching {
        val a = JSONArray(json)
        (0 until a.length()).map { i ->
            val o = a.getJSONObject(i)
            Chat(
                o.getString("id"), o.getString("title"), o.optString("kind", "Group"),
                if (o.isNull("members")) null else o.optInt("members"), o.optInt("files", 0)
            )
        }
    }.getOrDefault(emptyList())

    private fun loadChats() {
        chatsInfo.text = "Loading your groups…"
        val root = Tg.backupRoot(this).absolutePath
        bg.execute {
            val r = runCatching { Tg.init(this); Tg.py().callAttr("list_chats", root).toString() }
            runOnUiThread {
                val json = r.getOrElse { chatsInfo.text = "Couldn't load groups: ${it.message}"; return@runOnUiThread }
                if (json.trimStart().startsWith("{")) {
                    chatsInfo.text = "Couldn't load groups: " + JSONObject(json).optString("error")
                    return@runOnUiThread
                }
                chats = parseChats(json)
                Tg.prefs(this).edit().putString("chats_cache", json).apply()
                renderChats()
            }
        }
    }

    private fun renderChats() {
        if (!::chatList.isInitialized) return
        val q = chatSearch.text?.toString()?.trim().orEmpty()
        val shown = chats.filter { c ->
            (q.isEmpty() || c.title.contains(q, ignoreCase = true)) && when (chatFilter.checkedChipId) {
                R.id.chipGroups -> c.kind == "Group"
                R.id.chipChannels -> c.kind == "Channel"
                R.id.chipSelected -> c.id in selected
                else -> true
            }
        }
        chatList.removeAllViews()
        val dim = (status.currentTextColor and 0x00FFFFFF) or 0x99000000.toInt()
        for (c in shown) {
            val label = SpannableStringBuilder(c.title).append("\n")
            val start = label.length
            val bits = mutableListOf(c.kind)
            c.members?.let { bits += "%,d members".format(it) }
            if (c.files > 0) bits += "%,d files backed up".format(c.files)
            label.append(bits.joinToString(" · "))
            label.setSpan(RelativeSizeSpan(0.8f), start, label.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            label.setSpan(ForegroundColorSpan(dim), start, label.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            chatList.addView(MaterialCheckBox(this).apply {
                text = label
                isChecked = c.id in selected
                setPadding(paddingLeft, 8, paddingRight, 8)
                setOnCheckedChangeListener { _, on ->
                    if (on) selected += c.id else selected -= c.id
                    saveFields()
                    updateChatsInfo()
                }
            })
        }
        if (chats.isNotEmpty() && shown.isEmpty()) {
            chatList.addView(TextView(this).apply { text = "Nothing matches." ; setPadding(0, 16, 0, 16) })
        }
        updateChatsInfo()
    }

    private fun updateChatsInfo() {
        val total = chats.size
        val n = chats.count { it.id in selected }
        chatsInfo.text = when {
            total == 0 -> "No groups found yet — tap Refresh."
            n == 0 -> "$total groups & channels. Tick the ones to back up."
            StatusBus.running -> "$n of $total selected. Changes apply next time you start the backup."
            else -> "$n of $total selected."
        }
    }

    private fun sendCode() {
        val ph = phone.text.toString().trim()
        if (ph.isEmpty()) return toast("Enter your phone number")
        work("Sending code…", {
            if (Tg.init(this)) "already" else Tg.py().callAttr("send_code", ph).toString()
        }) { r ->
            when {
                r == "already" -> checkLogin()
                r == "ok" -> {
                    loginState.text = "Code sent — check your Telegram app (or SMS)."
                    findViewById<View>(R.id.codeBox).visibility = View.VISIBLE
                    findViewById<View>(R.id.btnLogin).visibility = View.VISIBLE
                    code.requestFocus()
                }
                else -> loginState.text = r.removePrefix("error: ")
            }
        }
    }

    private fun login() {
        val pwBox = findViewById<View>(R.id.passwordBox)
        val usePw = pwBox.visibility == View.VISIBLE
        val ph = phone.text.toString().trim()
        val c = code.text.toString().trim()
        val pw = password.text.toString()
        work("Logging in…", {
            if (usePw) Tg.py().callAttr("sign_in_password", pw).toString()
            else Tg.py().callAttr("sign_in", ph, c).toString()
        }) { r ->
            when (r) {
                "ok" -> checkLogin()
                "password" -> {
                    pwBox.visibility = View.VISIBLE
                    loginState.text = "Your account has two-step verification — enter that password."
                    password.requestFocus()
                }
                else -> loginState.text = r.removePrefix("error: ")
            }
        }
    }

    private fun logout() {
        if (StatusBus.running) SyncService.stop(this)
        selected.clear()
        chats = emptyList()
        Tg.prefs(this).edit().remove("chats_cache").putStringSet("selected_ids", emptySet()).apply()
        work("Logging out…", { Tg.py().callAttr("logout") }) { setLoggedIn(null) }
    }

    private fun toggleSync() {
        saveFields()
        if (StatusBus.running) {
            SyncService.stop(this)
            status.text = "Stopping…"
            return
        }
        if (!loggedIn) return toast("Log in first")
        if (Tg.syncTargets(this).isBlank()) return toast("Tick at least one group first")
        SyncService.start(this)
        btnSync.text = "Stop backup"
    }

    private fun refreshSyncButton() {
        btnSync.text = if (StatusBus.running) "Stop backup" else "Start backup"
        if (::chatsInfo.isInitialized && chats.isNotEmpty()) updateChatsInfo()
    }

    @SuppressLint("BatteryLife")
    private fun askBattery() {
        val pm = getSystemService(POWER_SERVICE) as PowerManager
        if (pm.isIgnoringBatteryOptimizations(packageName)) return toast("Already allowed ✓")
        runCatching {
            startActivity(Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName")))
        }.onFailure { startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS)) }
    }

    private fun toast(s: String) = Toast.makeText(this, s, Toast.LENGTH_LONG).show()
}
