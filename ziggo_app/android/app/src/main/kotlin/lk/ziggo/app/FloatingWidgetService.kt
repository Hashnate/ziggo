package lk.ziggo.app

import android.animation.ValueAnimator
import android.app.KeyguardManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import android.content.pm.ServiceInfo
import android.graphics.PixelFormat
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.provider.Settings
import android.view.Gravity
import android.view.LayoutInflater
import android.view.MotionEvent
import android.view.View
import android.view.ViewConfiguration
import android.view.WindowManager
import android.view.animation.DecelerateInterpolator
import android.widget.TextView
import org.json.JSONObject
import java.text.NumberFormat
import java.util.Locale
import kotlin.math.hypot

class FloatingWidgetService : Service() {

    companion object {
        const val ACTION_SHOW = "lk.ziggo.app.ACTION_SHOW_FLOATING_WIDGET"
        const val ACTION_HIDE = "lk.ziggo.app.ACTION_HIDE_FLOATING_WIDGET"
        const val ACTION_SHOW_RIDE_REQUEST = "lk.ziggo.app.ACTION_SHOW_RIDE_REQUEST"
        const val ACTION_HIDE_RIDE_REQUEST = "lk.ziggo.app.ACTION_HIDE_RIDE_REQUEST"

        const val EXTRA_RIDE_JSON = "ride_json"
        const val EXTRA_REQUEST_ID = "request_id"
        const val EXTRA_SEQ = "overlay_seq"
        const val EXTRA_RIDE_SEQ = "ride_seq"
        const val EXTRA_LAUNCH_RIDE_ACTION = "ziggo_launch_ride_action"
        const val EXTRA_LAUNCH_RIDE_JSON = "ziggo_launch_ride_json"

        private const val NOTIFICATION_ID = 8891
        private const val RIDE_ALARM_NOTIFICATION_ID = 7001
        private const val CHANNEL_ID = "ziggo_floating_overlay_v2"
        private const val FLUTTER_PREFS_NAME = "FlutterSharedPreferences"
        private const val PREF_HIDE_CMD = "flutter.ziggo_overlay_hide_cmd"
        private const val PREF_SHOW_JSON = "flutter.ziggo_overlay_show_json"
        private const val PREF_SHOW_CMD = "flutter.ziggo_overlay_show_cmd"
        private const val PREF_DECLINED_ID = "flutter.ziggo_overlay_declined_id"
        private const val DISMISSED_TTL_MS = 180_000L

        @Volatile
        private var activeInstance: FloatingWidgetService? = null

        @Volatile
        var isShowing: Boolean = false
            private set

        @Volatile
        var isRideRequestShowing: Boolean = false
            private set

        @Volatile
        var rideActionListener: ((action: String, rideJson: String) -> Unit)? = null

        @Volatile
        private var overlaySessionSeq: Long = 0L

        @Volatile
        private var rideSessionSeq: Long = 0L

        private val dismissedIdsLock = Any()
        private val dismissedRequestIds = LinkedHashMap<String, Long>()

        private val sharedMainHandler = Handler(Looper.getMainLooper())

        fun markRequestDismissed(requestId: String?) {
            if (requestId.isNullOrBlank()) return
            val now = SystemClock.elapsedRealtime()
            synchronized(dismissedIdsLock) {
                val it = dismissedRequestIds.entries.iterator()
                while (it.hasNext()) {
                    if (now - it.next().value > DISMISSED_TTL_MS) {
                        it.remove()
                    }
                }
                dismissedRequestIds[requestId] = now
                while (dismissedRequestIds.size > 50) {
                    val firstKey = dismissedRequestIds.keys.firstOrNull() ?: break
                    dismissedRequestIds.remove(firstKey)
                }
            }
        }

        fun isRequestDismissed(requestId: String?): Boolean {
            if (requestId.isNullOrBlank()) return false
            val now = SystemClock.elapsedRealtime()
            synchronized(dismissedIdsLock) {
                val ts = dismissedRequestIds[requestId] ?: return false
                if (now - ts > DISMISSED_TTL_MS) {
                    dismissedRequestIds.remove(requestId)
                    return false
                }
                return true
            }
        }

        fun canShowUnobstructedOverlay(context: Context): Boolean {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && !Settings.canDrawOverlays(context)) {
                return false
            }
            return isDeviceInteractive(context) && !isKeyguardLocked(context)
        }

        private fun isDeviceInteractive(context: Context): Boolean {
            return try {
                val pm = context.getSystemService(Context.POWER_SERVICE) as? PowerManager
                pm?.isInteractive ?: true
            } catch (_: Exception) {
                true
            }
        }

        private fun isKeyguardLocked(context: Context): Boolean {
            return try {
                val km = context.getSystemService(Context.KEYGUARD_SERVICE) as? KeyguardManager
                km?.isKeyguardLocked ?: false
            } catch (_: Exception) {
                false
            }
        }

        fun show(context: Context) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && !Settings.canDrawOverlays(context)) {
                return
            }
            val seq = overlaySessionSeq
            val inst = activeInstance
            if (inst != null && !inst.isDestroyedFlag && !inst.isStoppingFlag) {
                sharedMainHandler.post {
                    if (seq == overlaySessionSeq && !inst.isDestroyedFlag && !inst.isStoppingFlag) {
                        inst.bubbleRequested = true
                        inst.addOrUpdateFloatingWidget()
                    }
                }
                return
            }
            val intent = Intent(context, FloatingWidgetService::class.java).apply {
                action = ACTION_SHOW
                putExtra(EXTRA_SEQ, seq)
            }
            startServiceCompat(context, intent)
        }

        fun hide(context: Context) {
            overlaySessionSeq++
            rideSessionSeq++
            activeInstance?.isStoppingFlag = true
            sharedMainHandler.post {
                activeInstance?.handleHideAll()
            }
            try {
                val intent = Intent(context, FloatingWidgetService::class.java)
                context.stopService(intent)
            } catch (_: Exception) {
                // Ignore
            }
        }

        fun showRideRequest(context: Context, rideJson: String) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && !Settings.canDrawOverlays(context)) {
                return
            }
            val seq = overlaySessionSeq
            val rSeq = ++rideSessionSeq
            val inst = activeInstance
            if (inst != null && !inst.isDestroyedFlag && !inst.isStoppingFlag) {
                sharedMainHandler.post {
                    if (seq == overlaySessionSeq && rSeq == rideSessionSeq && !inst.isDestroyedFlag && !inst.isStoppingFlag) {
                        inst.showRideRequestOverlay(rideJson)
                    }
                }
                return
            }
            val intent = Intent(context, FloatingWidgetService::class.java).apply {
                action = ACTION_SHOW_RIDE_REQUEST
                putExtra(EXTRA_RIDE_JSON, rideJson)
                putExtra(EXTRA_SEQ, seq)
                putExtra(EXTRA_RIDE_SEQ, rSeq)
            }
            startServiceCompat(context, intent)
        }

        fun hideRideRequest(context: Context, requestId: String? = null) {
            rideSessionSeq++
            markRequestDismissed(requestId)
            sharedMainHandler.post {
                activeInstance?.handleHideRideRequest(requestId)
            }
            if (activeInstance == null && isRideRequestShowing) {
                try {
                    val intent = Intent(context, FloatingWidgetService::class.java).apply {
                        action = ACTION_HIDE_RIDE_REQUEST
                        if (requestId != null) {
                            putExtra(EXTRA_REQUEST_ID, requestId)
                        }
                    }
                    context.startService(intent)
                } catch (_: Exception) {
                    // Ignore
                }
            }
        }

        private fun startServiceCompat(context: Context, intent: Intent) {
            try {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    context.startForegroundService(intent)
                } else {
                    context.startService(intent)
                }
            } catch (_: Exception) {
                try {
                    context.startService(intent)
                } catch (_: Exception) {}
            }
        }
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private var windowManager: WindowManager? = null
    private var floatingView: View? = null
    private var layoutParams: WindowManager.LayoutParams? = null
    private var edgeAnimator: ValueAnimator? = null

    private var rideRequestView: View? = null
    private var rideLayoutParams: WindowManager.LayoutParams? = null
    private var countdownRunnable: Runnable? = null
    private var currentRequestId: String? = null
    private var currentExpiresAtMs: Long = 0L
    private var bubbleRequested: Boolean = false
    @Volatile
    private var isDestroyedFlag: Boolean = false
    @Volatile
    private var isStoppingFlag: Boolean = false
    private val trackedOverlayViews = mutableSetOf<View>()

    private var flutterPrefs: SharedPreferences? = null
    private val prefsListener = SharedPreferences.OnSharedPreferenceChangeListener { prefs, key ->
        if (key == PREF_HIDE_CMD) {
            val cmd = prefs.getString(PREF_HIDE_CMD, null) ?: return@OnSharedPreferenceChangeListener
            val reqId = cmd.substringBefore(":").takeIf { it.isNotBlank() && it != "all" }
            rideSessionSeq++
            markRequestDismissed(reqId)
            mainHandler.post {
                cancelRideAlarmNotification()
                handleHideRideRequest(reqId)
            }
        } else if (key == PREF_SHOW_CMD) {
            val rideJson = prefs.getString(PREF_SHOW_JSON, null) ?: return@OnSharedPreferenceChangeListener
            val reqId = try {
                extractRequestId(JSONObject(rideJson))
            } catch (_: Exception) {
                null
            }
            if (isRequestDismissed(reqId)) return@OnSharedPreferenceChangeListener
            mainHandler.post {
                if (!isDestroyedFlag && !isStoppingFlag && (bubbleRequested || isShowing) && !isRideRequestShowing) {
                    if (canShowUnobstructedOverlay(this)) {
                        startForegroundNotification()
                        showRideRequestOverlay(rideJson)
                    }
                }
            }
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        activeInstance = this
        isDestroyedFlag = false
        isStoppingFlag = false
        windowManager = (getSystemService(Context.WINDOW_SERVICE) as? WindowManager)
            ?: (getSystemService(WindowManager::class.java))
        createNotificationChannel()
        try {
            flutterPrefs = getSharedPreferences(FLUTTER_PREFS_NAME, Context.MODE_PRIVATE)?.also {
                it.registerOnSharedPreferenceChangeListener(prefsListener)
            }
        } catch (_: Exception) {}
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val action = intent?.action ?: ACTION_SHOW

        // Always satisfy Android 8+ startForegroundService contract before any stopSelf().
        startForegroundNotification()

        if (action == ACTION_HIDE) {
            handleHideAll()
            return START_NOT_STICKY
        }

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && !Settings.canDrawOverlays(this)) {
            handleHideAll()
            return START_NOT_STICKY
        }

        val intentSeq = intent?.getLongExtra(EXTRA_SEQ, overlaySessionSeq) ?: overlaySessionSeq
        if ((action == ACTION_SHOW || action == ACTION_SHOW_RIDE_REQUEST) && intentSeq != overlaySessionSeq) {
            if (!bubbleRequested && !isShowing && !isRideRequestShowing) {
                stopForegroundCompat()
                stopSelf(startId)
            }
            return START_NOT_STICKY
        }

        if (action == ACTION_SHOW) {
            isStoppingFlag = false
            bubbleRequested = true
            addOrUpdateFloatingWidget()
            return START_STICKY
        }

        if (action == ACTION_SHOW_RIDE_REQUEST) {
            isStoppingFlag = false
            val intentRideSeq = intent?.getLongExtra(EXTRA_RIDE_SEQ, rideSessionSeq) ?: rideSessionSeq
            val rideJson = intent?.getStringExtra(EXTRA_RIDE_JSON)
            if (rideJson.isNullOrBlank() || intentRideSeq != rideSessionSeq) {
                if (!bubbleRequested && !isShowing && !isRideRequestShowing) {
                    stopForegroundCompat()
                    stopSelf(startId)
                }
                return if (bubbleRequested) START_STICKY else START_NOT_STICKY
            }
            showRideRequestOverlay(rideJson)
            return START_STICKY
        }

        if (action == ACTION_HIDE_RIDE_REQUEST) {
            val reqId = intent?.getStringExtra(EXTRA_REQUEST_ID)
            handleHideRideRequest(reqId)
            return if (bubbleRequested) START_STICKY else START_NOT_STICKY
        }

        return START_STICKY
    }

    private fun handleHideAll() {
        isStoppingFlag = true
        bubbleRequested = false
        removeRideRequestOverlay()
        removeFloatingWidget()
        removeAllTrackedViews()
        stopForegroundCompat()
        stopSelf()
    }

    private fun handleHideRideRequest(reqId: String?) {
        if (reqId == null || currentRequestId == null || reqId == currentRequestId) {
            removeRideRequestOverlay()
            restoreBubbleOrStop()
        }
    }

    private fun startForegroundNotification() {
        try {
            val notification = buildForegroundNotification()
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
                startForeground(
                    NOTIFICATION_ID,
                    notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE
                )
            } else {
                startForeground(NOTIFICATION_ID, notification)
            }
        } catch (_: Exception) {
            try {
                startForeground(NOTIFICATION_ID, buildForegroundNotification())
            } catch (_: Exception) {}
        }
    }

    private fun stopForegroundCompat() {
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
                stopForeground(STOP_FOREGROUND_REMOVE)
            } else {
                @Suppress("DEPRECATION")
                stopForeground(true)
            }
        } catch (_: Exception) {}
    }

    private fun restoreBubbleOrStop() {
        if (isDestroyedFlag) return
        if (bubbleRequested) {
            addOrUpdateFloatingWidget()
        } else {
            stopForegroundCompat()
            stopSelf()
        }
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                CHANNEL_ID,
                "Ziggo Driver Overlay",
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = "Shows floating shortcut and incoming ride card when driver is online"
                setShowBadge(false)
                enableLights(false)
                enableVibration(false)
                setSound(null, null)
            }
            val manager = getSystemService(NotificationManager::class.java)
            manager?.createNotificationChannel(channel)
        }
    }

    private fun buildForegroundNotification(): Notification {
        createNotificationChannel()

        val launchIntent = packageManager.getLaunchIntentForPackage(packageName)?.apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_RESET_TASK_IF_NEEDED
        }
        val pendingIntent = if (launchIntent != null) {
            PendingIntent.getActivity(
                this,
                0,
                launchIntent,
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                    PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
                } else {
                    PendingIntent.FLAG_UPDATE_CURRENT
                }
            )
        } else null

        val builder = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            Notification.Builder(this, CHANNEL_ID)
        } else {
            @Suppress("DEPRECATION")
            Notification.Builder(this)
        }

        builder
            .setContentTitle("Ziggo Driver Online")
            .setContentText("Tap to return to Ziggo")
            .setSmallIcon(R.mipmap.launcher_icon)
            .setOngoing(true)

        if (pendingIntent != null) {
            builder.setContentIntent(pendingIntent)
        }

        return builder.build()
    }

    private fun overlayLayoutType(): Int {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
        } else {
            @Suppress("DEPRECATION")
            WindowManager.LayoutParams.TYPE_PHONE
        }
    }

    private fun showRideRequestOverlay(rideJson: String) {
        if (isDestroyedFlag) return
        val wm = (getSystemService(Context.WINDOW_SERVICE) as? WindowManager)
            ?: windowManager
            ?: return
        windowManager = wm

        val json = try {
            JSONObject(rideJson)
        } catch (_: Exception) {
            return
        }

        val reqId = extractRequestId(json)
        if (isRequestDismissed(reqId)) {
            restoreBubbleOrStop()
            return
        }

        // If this exact offer is already displayed on screen, keep its live
        // countdown running instead of recreating the overlay at 30s.
        if (isRideRequestShowing && rideRequestView != null && reqId != null && reqId == currentRequestId) {
            return
        }

        removeRideRequestOverlay()
        if (bubbleRequested && !isShowing) {
            addOrUpdateFloatingWidget()
        }

        currentRequestId = reqId

        val displayMetrics = resources.displayMetrics
        val cardWidth = (displayMetrics.widthPixels * 0.94).toInt()
        val topOffset = (32 * displayMetrics.density).toInt()

        val params = WindowManager.LayoutParams(
            cardWidth,
            WindowManager.LayoutParams.WRAP_CONTENT,
            overlayLayoutType(),
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE,
            PixelFormat.TRANSLUCENT
        ).apply {
            gravity = Gravity.TOP or Gravity.CENTER_HORIZONTAL
            x = 0
            y = topOffset
        }
        rideLayoutParams = params

        val view = LayoutInflater.from(this).inflate(R.layout.layout_floating_ride_request, null)
        rideRequestView = view

        val tvBadge = view.findViewById<TextView>(R.id.ride_overlay_badge)
        val tvCountdown = view.findViewById<TextView>(R.id.ride_overlay_countdown)
        val tvOpenApp = view.findViewById<TextView>(R.id.ride_overlay_open_app)
        val tvFare = view.findViewById<TextView>(R.id.ride_overlay_fare)
        val tvEarnings = view.findViewById<TextView>(R.id.ride_overlay_earnings)
        val tvMeta = view.findViewById<TextView>(R.id.ride_overlay_meta)
        val tvPickup = view.findViewById<TextView>(R.id.ride_overlay_pickup)
        val tvDrop = view.findViewById<TextView>(R.id.ride_overlay_drop)
        val btnDecline = view.findViewById<TextView>(R.id.ride_overlay_btn_decline)
        val btnAccept = view.findViewById<TextView>(R.id.ride_overlay_btn_accept)
        val headerView = view.findViewById<View>(R.id.ride_overlay_header)

        val isFood = isTruthy(json.opt("is_food"))
        val isMarket = isTruthy(json.opt("is_market"))
        val isFlash = isTruthy(json.opt("is_flash"))
        val isB2b = isTruthy(json.opt("is_back_to_back"))

        tvBadge.text = when {
            isB2b -> "NEXT RIDE"
            isMarket -> "MARKET DELIVERY"
            isFood -> "FOOD DELIVERY"
            isFlash -> "PARCEL DELIVERY"
            else -> "NEW RIDE"
        }

        btnAccept.text = when {
            isB2b -> "ACCEPT NEXT RIDE"
            isMarket || isFood -> "ACCEPT ORDER"
            isFlash -> "ACCEPT PARCEL"
            else -> "ACCEPT RIDE"
        }

        val fareVal = json.optDouble("fare", 0.0).takeIf { !it.isNaN() } ?: 0.0
        val earningsVal = json.optDouble("driver_earnings", fareVal).takeIf { !it.isNaN() } ?: fareVal
        val displayAmount = if (fareVal > 0.0) fareVal else earningsVal
        if (displayAmount > 0.0) {
            tvFare.text = "Rs. ${formatAmount(displayAmount)}"
            tvFare.visibility = View.VISIBLE
        } else {
            tvFare.visibility = View.GONE
        }
        if (earningsVal > 0.0 && fareVal > 0.0) {
            tvEarnings.text = "You earn Rs. ${formatAmount(earningsVal)}"
            tvEarnings.visibility = View.VISIBLE
        } else {
            tvEarnings.visibility = View.GONE
        }

        val distKm = json.optDouble("distance_km", 0.0).takeIf { !it.isNaN() } ?: 0.0
        val durMin = json.optInt("duration_min", 0)
        val paymentRaw = json.optString("payment_method", "cash").uppercase(Locale.US)
        val paymentLabel = if (paymentRaw.startsWith("CARD")) "CARD" else paymentRaw
        val metaParts = mutableListOf<String>()
        if (distKm > 0.0) metaParts.add(String.format(Locale.US, "%.1f km", distKm))
        if (durMin > 0) metaParts.add("$durMin min")
        if (paymentLabel.isNotBlank()) metaParts.add(paymentLabel)
        tvMeta.text = metaParts.joinToString(" • ")

        val pickupText = listOf(
            json.optString("restaurant_name", ""),
            json.optString("vendor_name", ""),
            json.optString("pickup_address", "")
        ).firstOrNull { it.isNotBlank() && it != "null" } ?: "Pickup location"
        val dropText = listOf(
            json.optString("drop_address", ""),
            json.optString("delivery_address", "")
        ).firstOrNull { it.isNotBlank() && it != "null" } ?: "Drop-off location"

        tvPickup.text = pickupText
        tvDrop.text = dropText

        val initialSeconds = json.optInt("expires_in_seconds", 30).coerceIn(3, 120)
        currentExpiresAtMs = SystemClock.elapsedRealtime() + initialSeconds * 1000L
        tvCountdown.text = "${initialSeconds}s"

        var actionHandled = false

        val timerTask = object : Runnable {
            override fun run() {
                if (!isRideRequestShowing || actionHandled || rideRequestView !== view) return
                val remaining = ((currentExpiresAtMs - SystemClock.elapsedRealtime() + 999L) / 1000L).toInt()
                if (remaining <= 0) {
                    cancelRideAlarmNotification()
                    removeRideRequestOverlay()
                    restoreBubbleOrStop()
                    return
                }
                tvCountdown.text = "${remaining}s"
                mainHandler.postDelayed(this, 500L)
            }
        }
        countdownRunnable = timerTask

        // Allow dragging the overlay vertically via its header
        headerView?.setOnTouchListener(object : View.OnTouchListener {
            private var initialY = 0
            private var initialTouchY = 0f

            override fun onTouch(v: View, event: MotionEvent): Boolean {
                val currentParams = rideLayoutParams ?: return false
                when (event.action) {
                    MotionEvent.ACTION_DOWN -> {
                        initialY = currentParams.y
                        initialTouchY = event.rawY
                        return true
                    }
                    MotionEvent.ACTION_MOVE -> {
                        val dy = (event.rawY - initialTouchY).toInt()
                        val maxY = (displayMetrics.heightPixels * 0.65).toInt()
                        currentParams.y = (initialY + dy).coerceIn(0, maxY)
                        try {
                            if (view.isAttachedToWindow) {
                                wm.updateViewLayout(view, currentParams)
                            }
                        } catch (_: Exception) {}
                        return true
                    }
                }
                return false
            }
        })

        tvOpenApp.setOnClickListener {
            if (actionHandled) return@setOnClickListener
            actionHandled = true
            removeRideRequestOverlay()
            openApp()
        }

        btnDecline.setOnClickListener {
            if (actionHandled) return@setOnClickListener
            actionHandled = true
            markRequestDismissed(reqId)
            recordDeclinedId(reqId)
            cancelRideAlarmNotification()
            removeRideRequestOverlay()
            restoreBubbleOrStop()
            val listener = rideActionListener
            if (listener != null) {
                mainHandler.post { listener.invoke("decline", rideJson) }
            }
        }

        btnAccept.setOnClickListener {
            if (actionHandled) return@setOnClickListener
            actionHandled = true
            markRequestDismissed(reqId)
            cancelRideAlarmNotification()
            removeRideRequestOverlay()
            val listener = rideActionListener
            if (listener != null) {
                mainHandler.post { listener.invoke("accept", rideJson) }
                openApp()
            } else {
                openApp(rideAction = "accept", rideJson = rideJson)
            }
        }

        try {
            trackedOverlayViews.add(view)
            wm.addView(view, params)
            isRideRequestShowing = true
            mainHandler.postDelayed(timerTask, 500L)
        } catch (_: Exception) {
            trackedOverlayViews.remove(view)
            isRideRequestShowing = false
            countdownRunnable?.let { mainHandler.removeCallbacks(it) }
            countdownRunnable = null
            rideRequestView = null
            rideLayoutParams = null
            currentRequestId = null
            currentExpiresAtMs = 0L
        }
    }

    private fun recordDeclinedId(reqId: String?) {
        if (reqId.isNullOrBlank()) return
        try {
            flutterPrefs?.edit()?.putString(PREF_DECLINED_ID, "$reqId:${System.currentTimeMillis()}")?.apply()
        } catch (_: Exception) {}
    }

    private fun removeRideRequestOverlay() {
        countdownRunnable?.let { mainHandler.removeCallbacks(it) }
        countdownRunnable = null
        currentRequestId = null
        currentExpiresAtMs = 0L
        isRideRequestShowing = false
        val wm = windowManager ?: return
        val view = rideRequestView ?: return
        rideRequestView = null
        rideLayoutParams = null
        safeRemoveView(wm, view)
    }

    private fun cancelRideAlarmNotification() {
        try {
            val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
            nm?.cancel(RIDE_ALARM_NOTIFICATION_ID)
        } catch (_: Exception) {}
    }

    private fun safeRemoveView(wm: WindowManager, view: View) {
        trackedOverlayViews.remove(view)
        try {
            wm.removeViewImmediate(view)
        } catch (_: Exception) {
            try {
                wm.removeView(view)
            } catch (_: Exception) {}
        }
    }

    private fun removeAllTrackedViews() {
        val wm = windowManager ?: return
        for (view in trackedOverlayViews.toList()) {
            safeRemoveView(wm, view)
        }
        trackedOverlayViews.clear()
    }

    private fun extractRequestId(json: JSONObject): String? {
        for (key in arrayOf("booking_id", "food_order_id", "market_order_id")) {
            val v = json.opt(key)
            if (v != null && v != JSONObject.NULL) {
                val s = v.toString()
                if (s.isNotBlank() && s != "0" && s != "null") return s
            }
        }
        return null
    }

    private fun isTruthy(v: Any?): Boolean {
        if (v == null || v == JSONObject.NULL) return false
        if (v is Boolean) return v
        val s = v.toString().lowercase(Locale.US)
        return s == "true" || s == "1"
    }

    private fun formatAmount(value: Double): String {
        return try {
            NumberFormat.getNumberInstance(Locale.US).apply {
                maximumFractionDigits = 0
                minimumFractionDigits = 0
            }.format(Math.round(value))
        } catch (_: Exception) {
            value.toInt().toString()
        }
    }

    private fun addOrUpdateFloatingWidget() {
        if (isDestroyedFlag) return
        val wm = (getSystemService(Context.WINDOW_SERVICE) as? WindowManager)
            ?: windowManager
            ?: return
        windowManager = wm

        if (floatingView != null && isShowing) {
            return
        }

        if (floatingView != null) {
            floatingView?.let { safeRemoveView(wm, it) }
            floatingView = null
        }

        val displayMetrics = resources.displayMetrics
        val screenHeight = displayMetrics.heightPixels

        val params = WindowManager.LayoutParams(
            WindowManager.LayoutParams.WRAP_CONTENT,
            WindowManager.LayoutParams.WRAP_CONTENT,
            overlayLayoutType(),
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                    WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS,
            PixelFormat.TRANSLUCENT
        ).apply {
            gravity = Gravity.TOP or Gravity.START
            x = 0
            y = (screenHeight * 0.45).toInt()
        }

        layoutParams = params

        val inflater = LayoutInflater.from(this)
        val view = inflater.inflate(R.layout.layout_floating_widget, null)
        floatingView = view

        val bubbleContainer = view.findViewById<View>(R.id.floating_bubble_container)
        val touchSlop = ViewConfiguration.get(this).scaledTouchSlop

        view.setOnTouchListener(object : View.OnTouchListener {
            private var initialX = 0
            private var initialY = 0
            private var initialTouchX = 0f
            private var initialTouchY = 0f
            private var touchStartTime = 0L

            override fun onTouch(v: View, event: MotionEvent): Boolean {
                val currentParams = layoutParams ?: return false
                when (event.action) {
                    MotionEvent.ACTION_DOWN -> {
                        edgeAnimator?.cancel()
                        initialX = currentParams.x
                        initialY = currentParams.y
                        initialTouchX = event.rawX
                        initialTouchY = event.rawY
                        touchStartTime = System.currentTimeMillis()

                        bubbleContainer?.animate()?.scaleX(0.92f)?.scaleY(0.92f)?.setDuration(100)?.start()
                        return true
                    }
                    MotionEvent.ACTION_MOVE -> {
                        val dx = (event.rawX - initialTouchX).toInt()
                        val dy = (event.rawY - initialTouchY).toInt()
                        currentParams.x = initialX + dx
                        currentParams.y = initialY + dy
                        try {
                            if (view.isAttachedToWindow) {
                                wm.updateViewLayout(view, currentParams)
                            }
                        } catch (_: Exception) {
                            // ignore
                        }
                        return true
                    }
                    MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                        bubbleContainer?.animate()?.scaleX(1.0f)?.scaleY(1.0f)?.setDuration(100)?.start()

                        val deltaDist = hypot(
                            (event.rawX - initialTouchX).toDouble(),
                            (event.rawY - initialTouchY).toDouble()
                        )
                        val duration = System.currentTimeMillis() - touchStartTime

                        if (deltaDist <= (touchSlop * 1.5) && duration < 500) {
                            // Click event — Bring Ziggo Driver app to front
                            openApp()
                        } else {
                            // Drag ended — Snap to left or right screen edge
                            snapToEdge()
                        }
                        return true
                    }
                }
                return false
            }
        })

        try {
            trackedOverlayViews.add(view)
            wm.addView(view, params)
            isShowing = true
        } catch (_: Exception) {
            trackedOverlayViews.remove(view)
            floatingView = null
            layoutParams = null
            isShowing = false
        }
    }

    private fun snapToEdge() {
        val wm = windowManager ?: return
        val view = floatingView ?: return
        val params = layoutParams ?: return

        val displayMetrics = resources.displayMetrics
        val screenWidth = displayMetrics.widthPixels
        val screenHeight = displayMetrics.heightPixels

        val viewWidth = if (view.width > 0) view.width else (64 * displayMetrics.density).toInt()
        val viewHeight = if (view.height > 0) view.height else (64 * displayMetrics.density).toInt()

        val targetX = if (params.x + viewWidth / 2 < screenWidth / 2) {
            0
        } else {
            screenWidth - viewWidth
        }

        val minY = (30 * displayMetrics.density).toInt()
        val maxY = screenHeight - viewHeight - (40 * displayMetrics.density).toInt()
        if (params.y < minY) params.y = minY
        if (params.y > maxY) params.y = maxY

        edgeAnimator?.cancel()
        val animator = ValueAnimator.ofInt(params.x, targetX).apply {
            duration = 220
            interpolator = DecelerateInterpolator()
            addUpdateListener { animation ->
                params.x = animation.animatedValue as Int
                try {
                    if (view.isAttachedToWindow) {
                        wm.updateViewLayout(view, layoutParams ?: params)
                    }
                } catch (_: Exception) {
                    // ignore
                }
            }
        }
        edgeAnimator = animator
        animator.start()
    }

    private fun openApp(rideAction: String? = null, rideJson: String? = null) {
        try {
            val launchIntent = (packageManager.getLaunchIntentForPackage(packageName)
                ?: Intent(this, MainActivity::class.java)).apply {
                addFlags(
                    Intent.FLAG_ACTIVITY_NEW_TASK or
                    Intent.FLAG_ACTIVITY_REORDER_TO_FRONT or
                    Intent.FLAG_ACTIVITY_SINGLE_TOP or
                    Intent.FLAG_ACTIVITY_RESET_TASK_IF_NEEDED
                )
                if (rideAction != null && rideJson != null) {
                    putExtra(EXTRA_LAUNCH_RIDE_ACTION, rideAction)
                    putExtra(EXTRA_LAUNCH_RIDE_JSON, rideJson)
                }
            }
            startActivity(launchIntent)
        } catch (_: Exception) {
            // ignore
        }
    }

    private fun removeFloatingWidget() {
        edgeAnimator?.cancel()
        edgeAnimator = null
        val wm = windowManager ?: return
        val view = floatingView ?: return
        floatingView = null
        layoutParams = null
        isShowing = false
        safeRemoveView(wm, view)
    }

    override fun onDestroy() {
        isDestroyedFlag = true
        try {
            flutterPrefs?.unregisterOnSharedPreferenceChangeListener(prefsListener)
        } catch (_: Exception) {}
        flutterPrefs = null
        removeRideRequestOverlay()
        removeFloatingWidget()
        removeAllTrackedViews()
        stopForegroundCompat()
        if (activeInstance === this) {
            activeInstance = null
        }
        super.onDestroy()
    }
}
