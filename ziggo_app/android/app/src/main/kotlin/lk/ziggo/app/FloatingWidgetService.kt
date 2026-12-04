package lk.ziggo.app

import android.animation.ValueAnimator
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.graphics.PixelFormat
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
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
        const val EXTRA_LAUNCH_RIDE_ACTION = "ziggo_launch_ride_action"
        const val EXTRA_LAUNCH_RIDE_JSON = "ziggo_launch_ride_json"

        private const val NOTIFICATION_ID = 8891
        private const val RIDE_ALARM_NOTIFICATION_ID = 7001
        private const val CHANNEL_ID = "ziggo_floating_overlay_v2"

        @Volatile
        var isShowing: Boolean = false
            private set

        @Volatile
        var isRideRequestShowing: Boolean = false
            private set

        @Volatile
        var rideActionListener: ((action: String, rideJson: String) -> Unit)? = null

        fun show(context: Context) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && !Settings.canDrawOverlays(context)) {
                return
            }
            val intent = Intent(context, FloatingWidgetService::class.java).apply {
                action = ACTION_SHOW
            }
            startServiceCompat(context, intent)
        }

        fun hide(context: Context) {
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
            val intent = Intent(context, FloatingWidgetService::class.java).apply {
                action = ACTION_SHOW_RIDE_REQUEST
                putExtra(EXTRA_RIDE_JSON, rideJson)
            }
            startServiceCompat(context, intent)
        }

        fun hideRideRequest(context: Context, requestId: String? = null) {
            if (!isRideRequestShowing) return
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

    private var rideRequestView: View? = null
    private var rideLayoutParams: WindowManager.LayoutParams? = null
    private var countdownRunnable: Runnable? = null
    private var currentRequestId: String? = null
    private var bubbleRequested: Boolean = false

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        windowManager = (getSystemService(Context.WINDOW_SERVICE) as? WindowManager)
            ?: (getSystemService(WindowManager::class.java))
        createNotificationChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val action = intent?.action ?: ACTION_SHOW

        if (action == ACTION_HIDE) {
            bubbleRequested = false
            removeRideRequestOverlay()
            removeFloatingWidget()
            stopForegroundCompat()
            stopSelf()
            return START_NOT_STICKY
        }

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && !Settings.canDrawOverlays(this)) {
            stopSelf()
            return START_NOT_STICKY
        }

        if (action == ACTION_SHOW) {
            bubbleRequested = true
            startForegroundNotification()
            if (!isRideRequestShowing) {
                addOrUpdateFloatingWidget()
            }
            return START_STICKY
        }

        if (action == ACTION_SHOW_RIDE_REQUEST) {
            val rideJson = intent?.getStringExtra(EXTRA_RIDE_JSON)
            if (rideJson.isNullOrBlank()) {
                return START_NOT_STICKY
            }
            startForegroundNotification()
            showRideRequestOverlay(rideJson)
            return START_STICKY
        }

        if (action == ACTION_HIDE_RIDE_REQUEST) {
            val reqId = intent?.getStringExtra(EXTRA_REQUEST_ID)
            if (reqId == null || currentRequestId == null || reqId == currentRequestId) {
                removeRideRequestOverlay()
                restoreBubbleOrStop()
            }
            return if (bubbleRequested) START_STICKY else START_NOT_STICKY
        }

        return START_STICKY
    }

    private fun startForegroundNotification() {
        try {
            val notification = buildForegroundNotification()
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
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
        val wm = (getSystemService(Context.WINDOW_SERVICE) as? WindowManager)
            ?: windowManager
            ?: return
        windowManager = wm

        val json = try {
            JSONObject(rideJson)
        } catch (_: Exception) {
            return
        }

        removeRideRequestOverlay()
        removeFloatingWidget()

        val reqId = extractRequestId(json)
        currentRequestId = reqId

        val displayMetrics = resources.displayMetrics
        val cardWidth = (displayMetrics.widthPixels * 0.94).toInt()
        val topOffset = (24 * displayMetrics.density).toInt()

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

        var remainingSeconds = json.optInt("expires_in_seconds", 30).coerceAtLeast(5)
        tvCountdown.text = "${remainingSeconds}s"

        var actionHandled = false

        val timerTask = object : Runnable {
            override fun run() {
                if (!isRideRequestShowing || actionHandled) return
                remainingSeconds -= 1
                if (remainingSeconds <= 0) {
                    cancelRideAlarmNotification()
                    removeRideRequestOverlay()
                    restoreBubbleOrStop()
                    return
                }
                tvCountdown.text = "${remainingSeconds}s"
                mainHandler.postDelayed(this, 1000L)
            }
        }
        countdownRunnable = timerTask
        mainHandler.postDelayed(timerTask, 1000L)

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
            wm.addView(view, params)
            isRideRequestShowing = true
        } catch (_: Exception) {
            isRideRequestShowing = false
            countdownRunnable?.let { mainHandler.removeCallbacks(it) }
            countdownRunnable = null
            rideRequestView = null
            currentRequestId = null
        }
    }

    private fun removeRideRequestOverlay() {
        countdownRunnable?.let { mainHandler.removeCallbacks(it) }
        countdownRunnable = null
        currentRequestId = null
        isRideRequestShowing = false
        val wm = windowManager ?: return
        val view = rideRequestView ?: return
        try {
            if (view.isAttachedToWindow) {
                wm.removeView(view)
            }
        } catch (_: Exception) {
            // ignore
        } finally {
            rideRequestView = null
            rideLayoutParams = null
        }
    }

    private fun cancelRideAlarmNotification() {
        try {
            val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
            nm?.cancel(RIDE_ALARM_NOTIFICATION_ID)
        } catch (_: Exception) {}
    }

    private fun extractRequestId(json: JSONObject): String? {
        for (key in arrayOf("booking_id", "food_order_id", "market_order_id")) {
            val v = json.opt(key)
            if (v != null && v != JSONObject.NULL) {
                val s = v.toString()
                if (s.isNotBlank() && s != "0") return s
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
        val wm = (getSystemService(Context.WINDOW_SERVICE) as? WindowManager)
            ?: windowManager
            ?: return
        windowManager = wm

        if (floatingView != null && isShowing) {
            return
        }

        if (floatingView != null) {
            try {
                if (floatingView?.isAttachedToWindow == true) {
                    wm.removeView(floatingView)
                }
            } catch (_: Exception) {}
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
            y = (screenHeight * 0.35).toInt()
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
            wm.addView(view, params)
            isShowing = true
        } catch (_: Exception) {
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

        val animator = ValueAnimator.ofInt(params.x, targetX).apply {
            duration = 220
            interpolator = DecelerateInterpolator()
            addUpdateListener { animation ->
                params.x = animation.animatedValue as Int
                try {
                    if (view.isAttachedToWindow) {
                        wm.updateViewLayout(view, params)
                    }
                } catch (_: Exception) {
                    // ignore
                }
            }
        }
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
        val wm = windowManager ?: return
        val view = floatingView ?: return
        try {
            if (view.isAttachedToWindow) {
                wm.removeView(view)
            }
        } catch (_: Exception) {
            // ignore
        } finally {
            floatingView = null
            isShowing = false
        }
    }

    override fun onDestroy() {
        removeRideRequestOverlay()
        removeFloatingWidget()
        stopForegroundCompat()
        super.onDestroy()
    }
}
