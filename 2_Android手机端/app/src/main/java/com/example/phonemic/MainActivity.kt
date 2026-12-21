package com.example.phonemic

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.view.WindowManager
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import java.io.BufferedInputStream
import java.io.InputStream
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.Inet4Address
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.NetworkInterface
import java.net.ServerSocket
import java.net.Socket
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.concurrent.thread
import kotlin.math.abs

/**
 * PhoneMic Android 端（与 Windows 端、macOS 端配套的简化版）。
 *
 * 流程：
 * 1. 启动即做两件事：
 *    - NSD 广播自己（服务名 "PhoneMic-<型号>"，类型 _phonemic._tcp.，端口 50007）
 *    - NSD 浏览同一 Wi‑Fi 下的电脑广播（服务名以 "Mac-" 或 "Win-" 开头），首页显示为电脑图标
 *    - 同时监听 TCP 50007，接受电脑主动连入（电脑点了本机图标）
 * 2. 点一下电脑图标（首次会请求麦克风权限）→ 建立 TCP 连接并互相发送 "HELLO <名字>\n"
 * 3. 进入说话界面：中间一个大圆，点一下开启麦克风（持续采集 48kHz 单声道 PCM 发给电脑），
 *    再点一下关闭。电脑发起连接时手机也同样自动进入说话界面。
 */
class MainActivity : Activity() {

    companion object {
        private const val PORT = 50007
        private const val DISCOVERY_PORT = 50008   // UDP 广播发现端口（不依赖 NSD/mDNS）
        private const val SERVICE_TYPE = "_phonemic._tcp."
        private const val PHONE_PREFIX = "PhoneMic-"
        private const val MAC_PREFIX = "Mac-"
        private const val WIN_PREFIX = "Win-"
        private const val REQ_MIC = 1001
        private const val SAMPLE_RATE = 48000
        private const val FRAMES_PER_PACKET = 960 // 20ms
        private const val ACCENT = 0xFF3B82F6.toInt()
        private const val ACCENT_DARK = 0xFF1D4ED8.toInt()
        private const val ACCENT_LIGHT = 0xFFE3EDFF.toInt()
        private const val UI_INK = 0xFF0F1115.toInt()
        private const val UI_SUB = 0xFF5F6875.toInt()
        private const val UI_FAINT = 0xFF98A2B3.toInt()
        private const val UI_BORDER = 0xFFE3E7EE.toInt()
        private const val UI_CARD = 0xFFFFFFFF.toInt()
        private const val UI_PILL_DARK = 0xFF111318.toInt()
        private const val UI_BLUE = 0xFF2F6FED.toInt()
        private const val UI_BLUE_SOFT = 0xFFE8F0FE.toInt()
    }

    private data class PcPeer(
        val serviceName: String,
        val displayName: String,
        val host: InetAddress,
        val port: Int
    )

    // 视图
    private lateinit var homeView: LinearLayout
    private lateinit var talkView: LinearLayout
    private lateinit var searchStatus: TextView
    private lateinit var devicesContainer: LinearLayout
    private lateinit var homeHint: TextView
    private lateinit var peerNameView: TextView
    private lateinit var talkStatusView: TextView
    private lateinit var circleButton: TextView
    private lateinit var levelBar: ProgressBar
    private val main = Handler(Looper.getMainLooper())

    // 发现
    private var nsdManager: NsdManager? = null
    private var registrationListener: NsdManager.RegistrationListener? = null
    private var discoveryListener: NsdManager.DiscoveryListener? = null
    @Volatile
    private var myServiceName = PHONE_PREFIX + (Build.MODEL ?: "Android")
    private val peers = LinkedHashMap<String, PcPeer>()   // 仅主线程访问
    private val resolveQueue = ArrayDeque<NsdServiceInfo>()
    private val seenServices = HashSet<String>()
    private var resolving = false

    // UDP 广播发现
    private val udpRunning = AtomicBoolean(false)
    private var udpRecvSocket: DatagramSocket? = null
    private var udpSendSocket: DatagramSocket? = null
    private val udpPeers = LinkedHashMap<String, PcPeer>()

    // 连接
    private val running = AtomicBoolean(false)
    @Volatile
    private var socket: Socket? = null
    private var serverSocket: ServerSocket? = null
    private val holding = AtomicBoolean(false)
    private var pendingMicAction: (() -> Unit)? = null
    private var pendingSocket: Socket? = null
    @Volatile
    private var levelPercent = 0

    private val levelTicker = object : Runnable {
        override fun run() {
            if (talkView.visibility == View.VISIBLE) {
                levelBar.progress = levelPercent
            }
            levelPercent = levelPercent * 6 / 10
            main.postDelayed(this, 60)
        }
    }

    // MARK: - Lifecycle

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        buildUi()
        running.set(true)
        registerService()
        startDiscovery()
        startUdpDiscovery()
        thread(name = "phonemic-server") { serverLoop() }
        updateHomeList()
    }

    override fun onResume() {
        super.onResume()
        main.removeCallbacks(levelTicker)
        main.post(levelTicker)
    }

    override fun onPause() {
        super.onPause()
        main.removeCallbacks(levelTicker)
    }

    override fun onDestroy() {
        running.set(false)
        udpRunning.set(false)
        try {
            udpRecvSocket?.close()
        } catch (_: Exception) {
        }
        try {
            udpSendSocket?.close()
        } catch (_: Exception) {
        }
        udpRecvSocket = null
        udpSendSocket = null
        main.removeCallbacks(levelTicker)
        holding.set(false)
        disconnectCurrent(showHint = false)
        try {
            serverSocket?.close()
        } catch (_: Exception) {
        }
        serverSocket = null
        unregisterNsd()
        super.onDestroy()
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode != REQ_MIC) return
        val action = pendingMicAction
        pendingMicAction = null
        val pending = pendingSocket
        pendingSocket = null
        if (grantResults.isNotEmpty() && grantResults[0] == PackageManager.PERMISSION_GRANTED) {
            action?.invoke()
        } else {
            try {
                pending?.close()
            } catch (_: Exception) {
            }
            disconnectCurrent(showHint = false)
            homeHint.text = "未授权麦克风，无法说话。\n请在 系统设置 → 应用 → PhoneMic → 权限 中允许「麦克风」后重试。"
        }
    }

    // MARK: - UI 构建

    private fun dp(value: Int): Int = (value * resources.displayMetrics.density).toInt()

    private fun bgDrawable(color: Int, radiusDp: Int, strokeColor: Int? = null, strokeDp: Int = 1): GradientDrawable =
        GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dp(radiusDp).toFloat()
            setColor(color)
            if (strokeColor != null) setStroke(dp(strokeDp), strokeColor)
        }

    private fun gradientBackground(): GradientDrawable = GradientDrawable(
        GradientDrawable.Orientation.TOP_BOTTOM,
        intArrayOf(0xFFF6F7FA.toInt(), 0xFFF0F2F6.toInt())
    )

    private fun ovalDrawable(color: Int): GradientDrawable = GradientDrawable().apply {
        shape = GradientDrawable.OVAL
        setColor(color)
    }

    private fun circleDrawable(on: Boolean): GradientDrawable = GradientDrawable().apply {
        shape = GradientDrawable.OVAL
        setGradientType(GradientDrawable.RADIAL_GRADIENT)
        setGradientRadius(dp(110).toFloat())
        setColors(
            if (on) intArrayOf(0xFF3B82F6.toInt(), 0xFF1D4ED8.toInt())
            else intArrayOf(0xFF8FB4F5.toInt(), 0xFF4B82E8.toInt())
        )
    }

    private fun buildUi() {
        val root = FrameLayout(this)
        root.background = gradientBackground()

        // ---------- 首页 ----------
        homeView = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(44), dp(20), dp(20))
        }
        val brandRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        val brandMark = TextView(this).apply {
            text = "P"
            textSize = 16f
            gravity = Gravity.CENTER
            setTextColor(Color.WHITE)
            setTypeface(typeface, Typeface.BOLD)
            background = ovalDrawable(UI_PILL_DARK)
        }
        brandRow.addView(brandMark, LinearLayout.LayoutParams(dp(36), dp(36)))
        val brandName = TextView(this).apply {
            text = "PhoneMic"
            textSize = 19f
            setTypeface(typeface, Typeface.BOLD)
            setTextColor(UI_INK)
            setPadding(dp(10), 0, 0, 0)
        }
        brandRow.addView(brandName)
        homeView.addView(brandRow)

        val subtitle = TextView(this).apply {
            text = "同一 Wi‑Fi 下，点一下电脑卡片开始使用；不在同一网络可用手动连接"
            textSize = 13f
            setTextColor(UI_SUB)
            setPadding(0, dp(16), 0, 0)
        }
        homeView.addView(subtitle)

        val manualButton = TextView(this).apply {
            text = "+  手动连接电脑（输入 IP）"
            textSize = 14f
            gravity = Gravity.CENTER
            setTextColor(Color.WHITE)
            setTypeface(typeface, Typeface.BOLD)
            background = bgDrawable(UI_PILL_DARK, 22)
            isClickable = true
            setOnClickListener { showManualDialog() }
            setPadding(dp(18), dp(11), dp(18), dp(11))
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            ).apply { topMargin = dp(16) }
        }
        homeView.addView(manualButton)

        val ipText = localIpAddresses().joinToString(" / ")
        val ipLabel = TextView(this).apply {
            text = if (ipText.isEmpty()) "本机 IP：未检测到网络（请连接 Wi‑Fi 或开启网络共享）"
            else "本机 IP：$ipText  端口 $PORT"
            textSize = 12f
            setTextColor(UI_SUB)
            background = bgDrawable(UI_CARD, 14, UI_BORDER)
            setPadding(dp(14), dp(8), dp(14), dp(8))
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            ).apply { topMargin = dp(12) }
        }
        homeView.addView(ipLabel)

        searchStatus = TextView(this).apply {
            text = "正在搜索同一 Wi‑Fi 下的电脑…"
            textSize = 14f
            setTextColor(UI_SUB)
            setPadding(0, dp(22), 0, dp(10))
        }
        homeView.addView(searchStatus)

        devicesContainer = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
        }
        homeView.addView(
            devicesContainer,
            LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            )
        )

        homeHint = TextView(this).apply {
            text = "① 电脑端打开 PhoneMic（Windows 或 macOS）\n" +
                "② 同一 Wi‑Fi：点电脑卡片；不同网络：USB 数据线，或开启 USB / 蓝牙网络共享后点“手动连接电脑”填电脑端显示的 IP\n" +
                "③ 进入后点一下中间大圆开启麦克风，再点一下关闭\n" +
                "（蓝牙本身不能传麦克风音频）"
            textSize = 12f
            setTextColor(UI_SUB)
            setLineSpacing(dp(5).toFloat(), 1f)
            setPadding(0, dp(22), 0, 0)
        }
        homeView.addView(
            homeHint,
            LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            )
        )

        // ---------- 说话页 ----------
        talkView = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(dp(24), dp(52), dp(24), dp(28))
            visibility = View.GONE
        }
        val backPill = TextView(this).apply {
            text = "←  返回"
            textSize = 14f
            setTextColor(UI_INK)
            gravity = Gravity.CENTER
            background = bgDrawable(UI_CARD, 20, UI_BORDER)
            isClickable = true
            setOnClickListener { disconnectCurrent(showHint = true) }
            setPadding(dp(18), dp(10), dp(18), dp(10))
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            ).apply { gravity = Gravity.START }
        }
        peerNameView = TextView(this).apply {
            text = ""
            textSize = 21f
            setTypeface(typeface, Typeface.BOLD)
            setTextColor(UI_INK)
            gravity = Gravity.CENTER
            setPadding(0, dp(26), 0, dp(8))
        }
        val halo = View(this).apply { background = ovalDrawable(0xFFE9EEF7.toInt()) }
        val ring = View(this).apply { background = ovalDrawable(0xFFD8E3F5.toInt()) }
        circleButton = TextView(this).apply {
            text = "点击\n说话"
            textSize = 26f
            gravity = Gravity.CENTER
            setTextColor(Color.WHITE)
            setTypeface(typeface, Typeface.BOLD)
            background = circleDrawable(false)
            isClickable = true
            setOnClickListener { toggleMic() }
        }
        val circleStack = FrameLayout(this).apply {
            layoutParams = LinearLayout.LayoutParams(dp(300), dp(300)).apply {
                topMargin = dp(22)
                bottomMargin = dp(10)
            }
        }
        fun centered(child: View, sizeDp: Int) {
            val lp = FrameLayout.LayoutParams(dp(sizeDp), dp(sizeDp))
            lp.gravity = Gravity.CENTER
            circleStack.addView(child, lp)
        }
        centered(halo, 288)
        centered(ring, 240)
        centered(circleButton, 196)

        levelBar = ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal).apply {
            max = 100
            progress = 0
        }
        talkStatusView = TextView(this).apply {
            text = ""
            textSize = 14f
            setTextColor(UI_SUB)
            gravity = Gravity.CENTER
            setPadding(0, dp(14), 0, dp(16))
        }
        val hintFoot = TextView(this).apply {
            text = "提示：电脑没有麦克风，说话在手机上点一下大圆开启（再点一下关闭）；电脑端大圆只是接收指示"
            textSize = 11f
            setTextColor(UI_FAINT)
            gravity = Gravity.CENTER
        }
        talkView.addView(backPill)
        talkView.addView(peerNameView)
        talkView.addView(circleStack)
        talkView.addView(
            levelBar,
            LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                dp(8)
            ).apply { topMargin = dp(6) }
        )
        talkView.addView(talkStatusView)
        talkView.addView(
            hintFoot,
            LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            )
        )

        root.addView(
            homeView,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
        )
        root.addView(
            talkView,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
        )
        setContentView(root)
    }

    private fun ensureMicPermission(action: () -> Unit) {
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
            action()
            return
        }
        pendingMicAction = action
        requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), REQ_MIC)
    }

    private fun showHome() {
        holding.set(false)
        levelPercent = 0
        levelBar.progress = 0
        talkView.visibility = View.GONE
        homeView.visibility = View.VISIBLE
        updateHomeList()
    }

    private fun showTalk(peerName: String, status: String) {
        peerNameView.text = "已连接：$peerName"
        talkStatusView.text = status
        homeView.visibility = View.GONE
        talkView.visibility = View.VISIBLE
        updateCircleState()
    }

    /// 采集失败时复位开关状态与界面提示。
    private fun failMic(text: String) {
        holding.set(false)
        main.post {
            updateCircleState()
            talkStatusView.text = text
        }
    }

    // MARK: - 设备图标列表

    /** 合并 mDNS(NSD) 与 UDP 广播发现到的电脑，按 IP:端口 去重。 */
    private fun allPeers(): List<PcPeer> {
        val seen = HashSet<String>()
        val out = ArrayList<PcPeer>()
        for (p in peers.values + udpPeers.values) {
            val key = (p.host.hostAddress ?: "") + ":" + p.port
            if (seen.add(key)) out.add(p)
        }
        return out.sortedBy { it.displayName }
    }

    private fun updateHomeList() {
        devicesContainer.removeAllViews()
        val list = allPeers()
        if (list.isEmpty()) {
            searchStatus.text = "正在搜索同一 Wi‑Fi 下的电脑…"
            devicesContainer.addView(makeEmptyCard())
            return
        }
        searchStatus.text = "发现 ${list.size} 台电脑"
        for (peer in list) {
            devicesContainer.addView(makeDeviceTile(peer))
        }
    }

    /**
     * UDP 广播发现（端口 50008）：解决“手机能看到电脑、电脑看不到手机”。
     * 手机每 2 秒广播自己的信标；同时监听电脑的信标，收到即显示到首页。
     */
    private fun startUdpDiscovery() {
        if (!udpRunning.compareAndSet(false, true)) return
        thread(name = "phonemic-udp-recv") {
            var sock: DatagramSocket? = null
            try {
                sock = DatagramSocket(DISCOVERY_PORT)
                sock.broadcast = true
                udpRecvSocket = sock
                val buf = ByteArray(1024)
                while (udpRunning.get()) {
                    val packet = DatagramPacket(buf, buf.size)
                    sock.receive(packet)
                    val text = String(packet.data.copyOfRange(0, packet.length), Charsets.UTF_8)
                    val parts = text.split("|")
                    if (parts.size < 4 || parts[0] != "PhoneMic") continue
                    val role = parts[1]
                    if (role != "win" && role != "mac") continue
                    val rawName = parts[2]
                    val port = parts[3].toIntOrNull() ?: PORT
                    val host = packet.address ?: continue
                    var display = rawName
                    if (display.startsWith(MAC_PREFIX)) display = display.removePrefix(MAC_PREFIX)
                    else if (display.startsWith(WIN_PREFIX)) display = display.removePrefix(WIN_PREFIX)
                    if (display.isBlank()) display = host.hostAddress ?: "电脑"
                    val key = "udp:${host.hostAddress}:$port"
                    main.post {
                        udpPeers[key] = PcPeer(key, display, host, port)
                        updateHomeList()
                    }
                }
            } catch (_: Exception) {
            } finally {
                try {
                    sock?.close()
                } catch (_: Exception) {
                }
                udpRecvSocket = null
            }
        }
        thread(name = "phonemic-udp-send") {
            var sock: DatagramSocket? = null
            try {
                sock = DatagramSocket()
                sock.broadcast = true
                udpSendSocket = sock
                val global = InetAddress.getByName("255.255.255.255")
                while (udpRunning.get()) {
                    val payload = "PhoneMic|phone|$myServiceName|$PORT".toByteArray(Charsets.UTF_8)
                    try {
                        sock.send(DatagramPacket(payload, payload.size, global, DISCOVERY_PORT))
                        for (ip in localIpAddresses()) {
                            val parts = ip.split(".")
                            if (parts.size == 4) {
                                val broadcast = parts[0] + "." + parts[1] + "." + parts[2] + ".255"
                                try {
                                    sock.send(
                                        DatagramPacket(
                                            payload, payload.size,
                                            InetAddress.getByName(broadcast), DISCOVERY_PORT
                                        )
                                    )
                                } catch (_: Exception) {
                                }
                            }
                        }
                    } catch (_: Exception) {
                    }
                    Thread.sleep(2000)
                }
            } catch (_: Exception) {
            } finally {
                try {
                    sock?.close()
                } catch (_: Exception) {
                }
                udpSendSocket = null
            }
        }
    }

    /** 空状态卡片：白色圆角 + 同心圆“雷达” + 提示（与 Windows 端一致）。 */
    private fun makeEmptyCard(): View {
        val card = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            background = bgDrawable(UI_CARD, 26, UI_BORDER)
            setPadding(dp(18), dp(18), dp(18), dp(18))
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            )
        }
        val radar = FrameLayout(this)
        fun circleIn(sizeDp: Int, color: Int, stroke: Int? = null) {
            val v = View(this).apply {
                background = if (stroke != null) bgDrawable(color, sizeDp / 2, stroke, 2)
                else ovalDrawable(color)
            }
            val lp = FrameLayout.LayoutParams(dp(sizeDp), dp(sizeDp))
            lp.gravity = Gravity.CENTER
            radar.addView(v, lp)
        }
        circleIn(104, 0xFFEAF0FA.toInt())
        circleIn(74, 0xFFD9E4F5.toInt())
        circleIn(46, 0xFFC3D4F0.toInt())
        circleIn(28, UI_CARD, UI_INK)
        card.addView(radar, LinearLayout.LayoutParams(dp(112), dp(112)))

        val col = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(14), 0, 0, 0)
        }
        col.addView(TextView(this).apply {
            text = "正在搜索附近的电脑…"
            textSize = 17f
            setTextColor(UI_INK)
            setTypeface(typeface, Typeface.BOLD)
        })
        col.addView(TextView(this).apply {
            text = "请在电脑端打开 PhoneMic（顶栏会显示本机 IP）"
            textSize = 12f
            setTextColor(UI_SUB)
            setPadding(0, dp(4), 0, dp(8))
        })
        col.addView(TextView(this).apply {
            text = "不在同一网络？用数据线或网络共享，再点“手动连接电脑”"
            textSize = 11f
            setTextColor(UI_BLUE)
            background = bgDrawable(UI_BLUE_SOFT, 12)
            setPadding(dp(10), dp(5), dp(10), dp(5))
        })
        card.addView(col)
        return card
    }

    private fun makeDeviceTile(peer: PcPeer): View {
        val card = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            background = bgDrawable(UI_CARD, 24, UI_BORDER)
            isClickable = true
            setPadding(dp(18), dp(18), dp(18), dp(18))
            setOnClickListener { onTapPeer(peer) }
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = dp(12) }
        }
        val icon = TextView(this).apply {
            text = "电脑"
            textSize = 16f
            gravity = Gravity.CENTER
            setTextColor(UI_BLUE)
            setTypeface(typeface, Typeface.BOLD)
            background = bgDrawable(UI_BLUE_SOFT, 18)
        }
        card.addView(icon, LinearLayout.LayoutParams(dp(72), dp(72)))
        val col = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), 0, 0, 0)
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }
        val nameView = TextView(this).apply {
            text = peer.displayName
            textSize = 17f
            setTextColor(UI_INK)
            setTypeface(typeface, Typeface.BOLD)
        }
        val tip = TextView(this).apply {
            text = "点一下连接 →  ${peer.host}"
            textSize = 12f
            setTextColor(UI_BLUE)
            setPadding(0, dp(4), 0, 0)
        }
        col.addView(nameView)
        col.addView(tip)
        card.addView(col)
        return card
    }

    /** 枚举本机的局域网 IPv4 地址（Wi‑Fi / USB 网络共享 / 蓝牙网络共享各对应一张网卡）。 */
    private fun localIpAddresses(): List<String> {
        val result = ArrayList<String>()
        try {
            val interfaces = NetworkInterface.getNetworkInterfaces() ?: return result
            for (nif in java.util.Collections.list(interfaces)) {
                if (!nif.isUp || nif.isLoopback) continue
                for (addr in java.util.Collections.list(nif.inetAddresses)) {
                    if (addr is Inet4Address && !addr.isLoopbackAddress) {
                        val ip = addr.hostAddress ?: continue
                        if (!ip.startsWith("169.254.") && !result.contains(ip)) result.add(ip)
                    }
                }
            }
        } catch (_: Exception) {
        }
        return result
    }

    /** 手动连接：输入电脑端首页右上角显示的“本机 IP”（端口固定 50007）。 */
    private fun showManualDialog() {
        val input = EditText(this).apply {
            hint = "电脑端显示的 IP，例如 192.168.1.23"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            setSingleLine(true)
        }
        val box = FrameLayout(this).apply {
            setPadding(dp(22), dp(6), dp(22), 0)
            addView(input)
        }
        AlertDialog.Builder(this)
            .setTitle("手动连接电脑")
            .setMessage("适用于 USB 数据线（需 adb 转发）、USB / 蓝牙网络共享、手机热点等不在同一 Wi‑Fi 的情况；电脑端 PhoneMic 首页右上角会显示它的 IP。")
            .setView(box)
            .setNegativeButton("取消", null)
            .setPositiveButton("连接") { _, _ ->
                val text = input.text.toString().trim()
                if (text.isNotEmpty()) {
                    val hostPart = if (text.contains(":")) text.substringBefore(":") else text
                    val addr = try {
                        InetAddress.getByName(hostPart)
                    } catch (e: Exception) {
                        null
                    }
                    if (addr == null) {
                        homeHint.text = "地址无效：请输入电脑端显示的 IP，例如 192.168.1.23"
                    } else {
                        val port = if (text.contains(":")) {
                            text.substringAfter(":").trim().toIntOrNull() ?: PORT
                        } else PORT
                        val name = "手动-${addr.hostAddress}"
                        val peer = PcPeer(name, name, addr, port)
                        peers[name] = peer
                        updateHomeList()
                        ensureMicPermission { connectTo(peer) }
                    }
                }
            }
            .show()
    }

    private fun onTapPeer(peer: PcPeer) {
        ensureMicPermission { connectTo(peer) }
    }

    // MARK: - NSD 广播 + 发现

    private fun registerService() {
        try {
            val manager = getSystemService(NSD_SERVICE) as NsdManager
            nsdManager = manager
            val info = NsdServiceInfo().apply {
                serviceName = myServiceName
                serviceType = SERVICE_TYPE
                port = PORT
            }
            val listener = object : NsdManager.RegistrationListener {
                override fun onServiceRegistered(serviceInfo: NsdServiceInfo) {
                    // 重名时系统会自动改名，同步一下保证 HELLO 名字准确
                    val registered = serviceInfo.serviceName
                    if (!registered.isNullOrBlank()) myServiceName = registered
                }

                override fun onRegistrationFailed(serviceInfo: NsdServiceInfo, errorCode: Int) {
                    main.post {
                        homeHint.text = "Wi‑Fi 发现注册失败（错误码 $errorCode）。\n仍可尝试：在电脑端点本机图标，或检查是否允许了「附近设备」权限。"
                    }
                }

                override fun onServiceUnregistered(serviceInfo: NsdServiceInfo) {}

                override fun onUnregistrationFailed(serviceInfo: NsdServiceInfo, errorCode: Int) {}
            }
            registrationListener = listener
            manager.registerService(info, NsdManager.PROTOCOL_DNS_SD, listener)
        } catch (e: Exception) {
            homeHint.text = "NSD 不可用：${e.message}"
        }
    }

    private fun startDiscovery() {
        val manager = nsdManager ?: return
        val listener = object : NsdManager.DiscoveryListener {
            override fun onDiscoveryStarted(regType: String) {}

            override fun onServiceFound(service: NsdServiceInfo) {
                val name = service.serviceName ?: return
                main.post {
                    if (!name.startsWith(MAC_PREFIX) && !name.startsWith(WIN_PREFIX)) return@post
                    if (seenServices.contains(name)) return@post
                    seenServices.add(name)
                    resolveQueue.addLast(service)
                    resolveNext()
                }
            }

            override fun onServiceLost(service: NsdServiceInfo) {
                val name = service.serviceName ?: return
                main.post {
                    seenServices.remove(name)
                    if (peers.remove(name) != null) updateHomeList()
                }
            }

            override fun onDiscoveryStopped(serviceType: String) {}

            override fun onStartDiscoveryFailed(serviceType: String, errorCode: Int) {
                main.post {
                    searchStatus.text = "Wi‑Fi 发现启动失败（错误码 $errorCode）\n可检查是否允许了「附近设备 / 位置信息」权限"
                }
            }

            override fun onStopDiscoveryFailed(serviceType: String, errorCode: Int) {}
        }
        discoveryListener = listener
        try {
            manager.discoverServices(SERVICE_TYPE, NsdManager.PROTOCOL_DNS_SD, listener)
        } catch (e: Exception) {
            searchStatus.text = "Wi‑Fi 发现不可用：${e.message}"
        }
    }

    private fun resolveNext() {
        if (resolving) return
        val next = resolveQueue.removeFirstOrNull() ?: return
        resolving = true
        val listener = object : NsdManager.ResolveListener {
            override fun onResolveFailed(serviceInfo: NsdServiceInfo, errorCode: Int) {
                main.post {
                    resolving = false
                    seenServices.remove(serviceInfo.serviceName ?: "")
                    resolveNext()
                }
            }

            override fun onServiceResolved(serviceInfo: NsdServiceInfo) {
                main.post {
                    resolving = false
                    val name = serviceInfo.serviceName ?: ""
                    val host: InetAddress? = if (Build.VERSION.SDK_INT >= 34) {
                        serviceInfo.hostAddresses.firstOrNull()
                    } else {
                        @Suppress("DEPRECATION")
                        serviceInfo.host
                    }
                    if (host != null && (name.startsWith(MAC_PREFIX) || name.startsWith(WIN_PREFIX))) {
                        val display = when {
                            name.startsWith(MAC_PREFIX) -> name.removePrefix(MAC_PREFIX)
                            else -> name.removePrefix(WIN_PREFIX)
                        }.ifEmpty { name }
                        peers[name] = PcPeer(name, display, host, serviceInfo.port)
                        updateHomeList()
                    }
                    resolveNext()
                }
            }
        }
        try {
            nsdManager?.resolveService(next, listener)
        } catch (e: Exception) {
            resolving = false
        }
    }

    private fun unregisterNsd() {
        val manager = nsdManager
        val dl = discoveryListener
        discoveryListener = null
        if (dl != null) {
            try {
                manager?.stopServiceDiscovery(dl)
            } catch (_: Exception) {
            }
        }
        val rl = registrationListener
        registrationListener = null
        if (rl != null) {
            try {
                manager?.unregisterService(rl)
            } catch (_: Exception) {
            }
        }
        nsdManager = null
    }

    // MARK: - TCP 服务器（电脑主动连入）

    private fun serverLoop() {
        try {
            val ss = ServerSocket(PORT)
            serverSocket = ss
            while (running.get()) {
                val s = ss.accept()
                main.post {
                    // 电脑点了本机图标：同样先确保麦克风权限，再握手进入说话界面
                    homeHint.text = "电脑已接入，正在握手…"
                    pendingSocket = s
                    ensureMicPermission {
                        pendingSocket = null
                        thread(name = "phonemic-handshake") { onSocketReady(s, "电脑") }
                    }
                }
            }
        } catch (e: Exception) {
            if (running.get()) {
                main.post { homeHint.text = "监听端口 $PORT 失败：${e.message}" }
            }
        }
    }

    // MARK: - 主动连接电脑

    private fun connectTo(peer: PcPeer) {
        showTalk(peer.displayName, "正在连接 ${peer.displayName}…")
        thread(name = "phonemic-connect") {
            try {
                val s = Socket()
                s.connect(InetSocketAddress(peer.host, peer.port), 5000)
                onSocketReady(s, peer.displayName)
            } catch (e: Exception) {
                main.post {
                    showHome()
                    homeHint.text = "连接 ${peer.host.hostAddress}:${peer.port} 失败：${e.message ?: e.javaClass.simpleName}\n" +
                        "① 确认电脑端 PhoneMic 已打开并在前台，且填的是电脑端顶栏显示的局域网 IP（不要填 VPN / 虚拟网卡地址）；\n" +
                        "② 手机与电脑需网络互通：同一 Wi‑Fi，或电脑连接手机热点 / USB 或蓝牙网络共享；\n" +
                        "③ 电脑端 Windows 防火墙需放行 TCP 50007（在电脑端“虚拟麦克风”页可一键放行）。"
                }
            }
        }
    }

    // MARK: - 握手 + 收尾

    private fun readLine(input: InputStream): String? {
        val sb = StringBuilder()
        while (true) {
            val b = input.read()
            if (b == -1) return if (sb.isEmpty()) null else sb.toString()
            val c = b.toChar()
            if (c == '\n') return sb.toString()
            if (c != '\r') sb.append(c)
        }
    }

    private fun onSocketReady(s: Socket, fallbackName: String) {
        val old = socket
        socket = s
        holding.set(false)
        try {
            old?.close()
        } catch (_: Exception) {
        }

        // 先发 HELLO（自己是谁），再读对方的 HELLO 行
        var remote = fallbackName
        var errText: String? = null
        try {
            val out = s.getOutputStream()
            synchronized(s) {
                out.write("HELLO $myServiceName\n".toByteArray(Charsets.UTF_8))
                out.flush()
            }
            val input = BufferedInputStream(s.getInputStream())
            val line = readLine(input)
            if (line != null) {
                var raw = line.trim()
                if (raw.uppercase().startsWith("HELLO")) raw = raw.substring(5).trim()
                if (raw.startsWith(MAC_PREFIX)) raw = raw.removePrefix(MAC_PREFIX)
                if (raw.startsWith(WIN_PREFIX)) raw = raw.removePrefix(WIN_PREFIX)
                if (raw.isNotEmpty()) remote = raw
            }
            // 握手后电脑不会再发数据，用同一个流等对方断开
            main.post {
                if (socket !== s) return@post
                showTalk(remote, "已连接 · 点一下大圆开启麦克风（再点一下关闭）")
                ensureMicPermission { }
            }
            val buf = ByteArray(256)
            while (!s.isClosed) {
                val n = input.read(buf)
                if (n < 0) break
            }
        } catch (e: Exception) {
            errText = "握手/通信异常：${e.message ?: e.javaClass.simpleName}"
        }

        if (socket === s) {
            socket = null
            holding.set(false)
            val message = errText
            main.post {
                showHome()
                homeHint.text = message ?: "已断开连接。点一下电脑图标可重新连接"
            }
        }
    }

    private fun disconnectCurrent(showHint: Boolean) {
        holding.set(false)
        val s = socket
        socket = null
        try {
            s?.close()
        } catch (_: Exception) {
        }
        showHome()
        if (showHint) {
            homeHint.text = "已断开连接。点一下电脑图标可重新连接"
        }
    }

    // MARK: - 点击大圆：开 / 关 麦克风

    /// 点击大圆切换麦克风状态：第一次点击开启并持续发送，再次点击关闭。
    private fun toggleMic() {
        if (socket == null) return
        if (holding.get()) {
            stopMic()
        } else {
            startMic()
        }
    }

    private fun startMic() {
        if (socket == null) return
        if (!holding.compareAndSet(false, true)) return
        updateCircleState()
        talkStatusView.text = "麦克风已开启 · 正在发送声音（再点一次关闭）"
        thread(name = "phonemic-capture") { captureLoop() }
    }

    private fun stopMic() {
        if (!holding.getAndSet(false)) return
        updateCircleState()
        if (socket != null) {
            talkStatusView.text = "已连接 · 点一下大圆开启麦克风（再点一下关闭）"
        }
        levelPercent = 0
        main.post { levelBar.progress = 0 }
    }

    /// 根据麦克风开关状态更新大圆外观与文字。
    private fun updateCircleState() {
        val on = holding.get()
        circleButton.text = if (on) "正在\n说话\n点一下关闭" else "点击\n说话"
        circleButton.textSize = if (on) 20f else 26f
        circleButton.background = circleDrawable(on)
    }

    private fun captureLoop() {
        val minBuf = AudioRecord.getMinBufferSize(
            SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT
        )
        if (minBuf <= 0) {
            failMic("本机不支持 48kHz 单声道采集")
            return
        }
        val record = try {
            AudioRecord(
                MediaRecorder.AudioSource.VOICE_RECOGNITION,
                SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                maxOf(minBuf, FRAMES_PER_PACKET * 8)
            )
        } catch (e: Exception) {
            failMic("无法创建麦克风：${e.message}")
            return
        }
        if (record.state != AudioRecord.STATE_INITIALIZED) {
            record.release()
            failMic("麦克风初始化失败（可能被其他应用占用）")
            return
        }
        try {
            record.startRecording()
        } catch (e: Exception) {
            record.release()
            failMic("启动录音失败：${e.message}")
            return
        }

        val shorts = ShortArray(FRAMES_PER_PACKET)
        val header = ByteBuffer.allocate(12).order(ByteOrder.LITTLE_ENDIAN)
        val payload = ByteBuffer.allocate(FRAMES_PER_PACKET * 2).order(ByteOrder.LITTLE_ENDIAN)
        try {
            while (holding.get()) {
                val s = socket ?: break
                if (s.isClosed) break
                val n = record.read(shorts, 0, FRAMES_PER_PACKET)
                if (n <= 0) {
                    if (n < 0) break
                    continue
                }
                var peak = 0
                for (i in 0 until n) {
                    val a = abs(shorts[i].toInt())
                    if (a > peak) peak = a
                }
                val percent = peak * 100 / 32768
                if (percent > levelPercent) levelPercent = percent

                // 帧格式：[样本数][采样率][声道数][Int16 LE 样本...]，均为小端 UInt32 头
                header.clear()
                header.putInt(n)
                header.putInt(SAMPLE_RATE)
                header.putInt(1)
                payload.clear()
                for (i in 0 until n) payload.putShort(shorts[i])

                try {
                    synchronized(s) {
                        val out = s.getOutputStream()
                        out.write(header.array())
                        out.write(payload.array(), 0, n * 2)
                        out.flush()
                    }
                } catch (_: Exception) {
                    break
                }
            }
        } finally {
            try {
                record.stop()
            } catch (_: Exception) {
            }
            try {
                record.release()
            } catch (_: Exception) {
            }
            // 若采集循环因异常退出，这里兜底把开关状态与界面复位
            if (holding.getAndSet(false)) {
                main.post {
                    updateCircleState()
                    if (socket != null) {
                        talkStatusView.text = "已连接 · 点一下大圆开启麦克风（再点一下关闭）"
                    }
                    levelPercent = 0
                }
            }
        }
    }
}
