# CLAUDE.md — Ziggo Super App

Read this file first whenever you receive a task in this repo. It is the single source of truth for layout, conventions, and where things live so you can skip discovery and jump straight to the right file.

---

## 0. Live site, staging and branches (read first)

Ziggo is **live in production**. Two checkouts sit on the same server:

| | Live (ziggo.lk) | Staging (test.ziggo.lk) |
| --- | --- | --- |
| Folder | `/var/www/ziggo` | `/var/www/ziggo-staging` |
| Branch | `main` only | `dev` |
| Backend | `ziggo_backend` on `:8030`, Postgres `ziggo_postgres` | `ziggo_backend_staging` on `127.0.0.1:8031`, Postgres `ziggo_postgres_staging` |

- **Only `main` is ever deployed to the live site.** New work goes feature branch → `dev` (runs on staging) → `main` only at a release the owner approves.
- **Never edit files or switch branches in `/var/www/ziggo`.** A git hook puts that folder back on `main` after any checkout, and its branch list only knows `main`.
- **The live backend runs a sealed image.** `docker-compose.override.yml` in the live folder removes the code bind mounts, so code reaches customers only through a deliberate deploy: `git pull --ff-only`, then `docker build --network=host -f ziggo_backend/Dockerfile -t ziggo-ziggo_backend:latest .`, then `docker compose up -d`.
- **Staging** has its own `.env`: `DEV_MODE=true` (the API returns the OTP), no SMS or push credentials, payments in sandbox mode. `deploy/staging/refresh-data.sh` rebuilds its data from production's business setup plus generated customers, drivers and trips (no personal data). `deploy/staging/run-backend-tests.sh` runs the backend tests. Pushing a `staging-app-*` tag builds a test APK that talks only to test.ziggo.lk.
- Docker builds on this server need `--network=host`; on the default bridge network, package downloads crawl.

---

## 1. What this project is

Ziggo is a PickMe-style **ride + food + market + flash-parcel** super app for Sri Lanka.

Three deliverables live in this repo:

1. **`ziggo_app/`** — single Flutter binary that contains both the **customer** and **driver** UIs (chosen at the role-selection screen after login).
2. **`ziggo_backend/`** — FastAPI + SQLAlchemy (async) backend. It also serves the server-rendered **admin web panel** at `/admin/*`, whose code lives in the top-level `ziggo_admin_panel/`.
3. **`README.md`** — onboarding doc for a fresh dev (setup steps, demo credentials, end-to-end test flow).

Production uses Postgres 16, Notify.lk (OTP SMS), Firebase Cloud Messaging, Google Maps and Places, and the iPay / PayHere gateways. An integration whose credentials are empty falls back to a stub, which is how staging runs: the OTP is printed and returned by the API when `DEV_MODE=true`, and push notifications are skipped.

---

## 2. Repo layout

```
ziggo/
├── README.md                  Setup + demo credentials + end-to-end test
├── CLAUDE.md                  ← this file
├── ziggo_app/                 Flutter app (customer + driver)
│   ├── pubspec.yaml
│   ├── lib/
│   │   ├── main.dart                          Root: providers + auth-aware routing
│   │   ├── app/
│   │   │   ├── app_theme.dart                 Material 3 light theme (Outfit font)
│   │   │   ├── app_colors.dart
│   │   │   └── app_styles.dart
│   │   ├── config/                            (currently empty)
│   │   ├── core/
│   │   │   ├── network/
│   │   │   │   ├── api_client.dart            Dio + token interceptor, baseHost picker
│   │   │   │   └── ws_client.dart             WebSocket reconnect-safe wrapper
│   │   │   ├── storage/token_storage.dart     flutter_secure_storage wrapper
│   │   │   ├── map/
│   │   │   │   ├── ziggo_map.dart             Reusable OSM map widget
│   │   │   │   └── places.dart                Hard-coded Sri Lanka POIs
│   │   │   └── widgets/                       ambient_orbs, glass_card, skeleton, etc.
│   │   └── modules/
│   │       ├── auth/
│   │       │   ├── auth_provider.dart         Status + OTP send/verify + profile
│   │       │   └── screens/                   role_selection, phone_login, otp_verification
│   │       ├── common/screens/splash_screen.dart
│   │       ├── customer/
│   │       │   ├── booking_provider.dart      Ride lifecycle + WS subscription
│   │       │   ├── wallet_provider.dart
│   │       │   ├── addresses_provider.dart
│   │       │   ├── food_provider.dart
│   │       │   ├── market_provider.dart
│   │       │   ├── promos_provider.dart
│   │       │   ├── notifications_provider.dart
│   │       │   └── screens/                   home, fare_estimate, ride_tracking, rating,
│   │       │                                  ride_history, wallet, profile, flash_*,
│   │       │                                  food_*, market_*, restaurant_detail, support_*, …
│   │       └── driver/
│   │           ├── driver_provider.dart       Online toggle, location timer, accept/decline
│   │           └── screens/                   driver_home, driver_history, driver_registration
│   ├── assets/{images,icons}/
│   ├── android/ ios/ web/ windows/ macos/ linux/
│   └── test/
└── ziggo_backend/
    ├── requirements.txt
    ├── alembic.ini  alembic/                  Migrations (env reads SYNC_DATABASE_URL)
    ├── .env                                   Loaded by app/config.py via pydantic-settings
    ├── ziggo.db                               Default SQLite file (see §5)
    ├── seed.py                                Idempotent demo-data seeder
    ├── create_db.py  reset_db.py  migrate_flash.py    One-off DB scripts
    └── app/
        ├── main.py                            FastAPI app, mounts routers + /admin
        ├── config.py                          Pydantic Settings (.env loader)
        ├── database.py                        Async engine + get_db + Base
        ├── models/                            SQLAlchemy: user, booking, food, market, misc
        ├── schemas/                           Pydantic request/response models
        ├── services/
        │   ├── auth_service.py                OTP + JWT + get_current_user + require_role
        │   ├── fare_service.py                Haversine + fare engine + promo
        │   ├── matching_service.py            Nearest online+approved driver
        │   └── ws_manager.py                  In-memory pub/sub keyed by user_id
        └── api/v1/                            JSON routers: auth, customer, driver,
                                               bookings, food, market, admin, misc, ws, …

ziggo_admin_panel/                             Jinja2 admin served at /admin/* (cookie session),
├── routes.py                                  a top-level sibling of ziggo_backend/
├── templates/                                 login, dashboard, drivers, bookings, flash, …
└── static/
```

---

## 3. Backend — quick reference

### Run

```powershell
cd ziggo_backend
pip install -r requirements.txt
alembic upgrade head      # or: alembic revision --autogenerate -m "..." && alembic upgrade head
python seed.py            # idempotent
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

- API docs:    `http://localhost:8000/docs`
- Admin panel: `http://localhost:8000/admin/login`  (root `/` redirects here)
- Health:      `http://localhost:8000/health`

### Routers and prefixes (see [app/main.py](ziggo_backend/app/main.py))

| Prefix                  | File                                          | Purpose                                            |
| ----------------------- | --------------------------------------------- | -------------------------------------------------- |
| `/api/v1/auth`          | [app/api/v1/auth.py](ziggo_backend/app/api/v1/auth.py)         | `send-otp`, `verify-otp`, `me`                     |
| `/api/v1/customer`      | [app/api/v1/customer.py](ziggo_backend/app/api/v1/customer.py) | profile, addresses, wallet, notifications          |
| `/api/v1/driver`        | [app/api/v1/driver.py](ziggo_backend/app/api/v1/driver.py)     | register, location, online toggle, `me`            |
| `/api/v1/bookings`      | [app/api/v1/bookings.py](ziggo_backend/app/api/v1/bookings.py) | estimate, create, list, active, accept, decline, status, rate |
| `/api/v1/food`          | [app/api/v1/food.py](ziggo_backend/app/api/v1/food.py)         | restaurants list/detail/menu, orders               |
| `/api/v1/market`        | [app/api/v1/market.py](ziggo_backend/app/api/v1/market.py)     | vendors list, products, orders                     |
| `/api/v1/admin`         | [app/api/v1/admin.py](ziggo_backend/app/api/v1/admin.py)       | stats, create/approve/suspend drivers (JSON)       |
| `/api/v1` (misc)        | [app/api/v1/misc.py](ziggo_backend/app/api/v1/misc.py)         | promos, complaints, gold subscription              |
| `/ws`                   | [app/api/v1/ws.py](ziggo_backend/app/api/v1/ws.py)             | JWT-authed WebSocket (`?token=<jwt>`); admin cookie channels `/ws/admin` (Live Tracking) and `/ws/admin/customers` (Customer Map, superadmin/admin only) |
| `/admin/*`              | [ziggo_admin_panel/routes.py](ziggo_admin_panel/routes.py) | Jinja2 admin UI (cookie session via itsdangerous)  |

### Auth model

- Phone-OTP only (no passwords for customers/drivers). Admin panel login is phone + the admin user's stored password; an admin with no password set falls back to `admin123` (`ziggo_admin_panel/routes.py::admin_login_post`).
- `services/auth_service.py::get_current_user` is the OAuth2 bearer dependency. Use `require_role("customer"|"driver"|"admin")` to gate routes.
- Admin panel uses a separate signed cookie (`ziggo_admin`) via `itsdangerous.URLSafeSerializer`, NOT the JWT — see `ziggo_admin_panel/routes.py::current_admin`.
- WebSocket auth: token passed as `?token=` query param, decoded inline in `ws.py`.

### Booking state machine (see [app/api/v1/bookings.py](ziggo_backend/app/api/v1/bookings.py))

```
SEARCHING → ACCEPTED → ARRIVED → STARTED → COMPLETED
     │           │           │           │
     └───────────┴───────────┴───────────┴── CANCELLED   (any state above COMPLETED)
```

`VALID_TRANSITIONS` is enforced in `update_booking_status`. On `COMPLETED`:
- wallet payments → debit `Customer.wallet_balance` + write `WalletTransaction`
- driver totals → bump `Driver.total_earnings`, `today_earnings`, `today_rides`

On rate: customer rating updates the driver's aggregate `User.rating` and `User.total_rides`.

### Driver matching (see [app/services/matching_service.py](ziggo_backend/app/services/matching_service.py))

`find_nearest_driver(db, lat, lng, vehicle_type, max_distance_km, exclude_driver_id?)`
- Filters: `is_online=True`, `status=APPROVED`, `vehicle_type=<match>`, has current location.
- Pure Python loop using `haversine_km` — fine for demo, not for production scale.

### Fare engine (see [app/services/fare_service.py](ziggo_backend/app/services/fare_service.py))

`calculate_fare` (one vehicle type: estimates, booking create / accept / completion / destination change, public pages) and `calculate_fares_bulk` (the vehicle cards) share one set of pricing rules: (base + per-km + per-minute) × surge, minimum fare, category discount, boost, pickup fee, peak-hour and surge-zone surcharges, stop fees, flash weight tiers, return trips, promo codes, passenger deductible and commission. Rentals and courier have their own simpler rules.

Prices must not change by accident: `ziggo_backend/tests/test_fare_golden.py` holds both functions to 2,535 recorded results and checks that every vehicle card shows the same price, pickup fee and loyalty points as booking that vehicle. If a change is intended, re-record with `deploy/staging/run-backend-tests.sh record-fare-golden` and review the diff.

**Pickup fee**: `fare_settings.pickup_fee_rs` is a fixed rupee amount added once per ride or flash parcel, after the return-trip multiplier (commission applies to it). While it is empty, the older rule stays: `pickup_fee` % of per km × the driver's distance to the pickup. Staff enter rupees in Categories or Fare Settings. A booking keeps the fee it was booked with when re-priced (`bookings._booked_pickup_fee`). The Services form posts `form=services`, so prices it doesn't show aren't cleared. Tests: `tests/test_pickup_fee_rupees.py`.

Rates come from `FareSetting` rows (admin-editable at `/admin/fare-settings`); falls back to `DEFAULTS` constant if a row is missing.

**District fares & Per-KM rates** (`DistrictFare`; Services → District rates, `/admin/fare-settings/districts`, superadmin): a district's own per-km rate and/or base fare for one vehicle type from `start_date` to `end_date` (Sri Lanka days, inclusive), each with its own `is_active` switch. Rides and flash parcels starting in that district use its configured per-km rate and base fare (origin-based pricing, Option A) while it's switched on and its period covers today; otherwise national rates apply. A percentage pickup fee follows the district per-km rate (a fixed one doesn't), and minimum fare threshold guarantees remain enforced. The admin page refuses overlapping switched-on periods for the same district and vehicle. A booking keeps the district rates it was booked with when re-priced (accept, completion with actual GPS distance, destination change): `bookings._booked_district_fare` reads `district_base_fare` and `district_per_km_rate` from `fare_breakdown` and passes `district_fare=` to `calculate_fare`. `system_settings.district_fares_enabled` is no longer read.

**Trip distance** is a straight line (`haversine_km`) unless `SystemSettings.road_distance_enabled` is on (switch on `/admin/fare-settings`, off by default). Then rides and flash parcels use Google's driving route via [road_distance_service.py](ziggo_backend/app/services/road_distance_service.py) (Directions API, backend `GOOGLE_MAPS_API_KEY`; that key needs the Directions API enabled). Stops are passed through in order; the result is never shorter than the straight line; the 25 km/h time estimate follows it; answers are cached 30 min per route (points rounded to ~11 m). Google failing falls back to the straight line, and quotes then say `distance_source: "straight"` (`"road"` otherwise; no key while the switch is off). At COMPLETE TRIP the route is measured to where the driver tapped it. The pickup fee (driver → pickup), courier, rental and food/Mart delivery fees still use straight lines.

### Google Maps for the apps (server-side; see [maps_service.py](ziggo_backend/app/services/maps_service.py), [route_service.py](ziggo_backend/app/services/route_service.py))

The apps never call Google web services themselves (from app 1.1.5; older apps still do until the forced update). Each Google call logs `[maps] <api> <status> <ms>`; `MAPS_PROXY_ENABLED=false` switches them all off and the apps fall back to straight lines and built-in landmarks.
- `/api/v1/maps/*` (login required; Sri Lanka only; per-user hourly limits, 429 when over): `POST /route` (2–12 points, 30-min in-memory cache per route rounded to ~11 m), `GET /reverse-geocode`, `GET /autocomplete` + `GET /place` (one search = one Google session via the `session` token). A Google failure gives an empty answer, never an error. Addresses are not cached (Google's terms only allow keeping coordinates for a while).
- **One route per booking leg**, shared by driver and customer: `GET /bookings/{id}/route` ([booking_routes.py](ziggo_backend/app/api/v1/booking_routes.py)) returns `{version, leg, route}`. SEARCHING → `trip` (pickup→stops→drop, the driver's request-popup preview; any online approved driver may read it); ACCEPTED/ARRIVED → `to_pickup` (not while the driver finishes a prior trip); STARTED → `to_drop` (reuses the trip route when started at the pickup). Each leg is worked out once and stored in `bookings.trip_route`; `BookingResponse.route_version` shows when to fetch again.
- **Off route:** `POST /driver/location` calls `route_service.check_off_route`; more than 60 m from the route on 2 updates in a row → a new route in the background (at most once a minute, 15 per leg) and `route_changed` to both apps.
- `trip_route` is cleared when a trip completes or is cancelled (`update_booking_status`), on a new destination, and by the auto-cancel sweep (`forget_finished`) for every other way a booking ends. A new path that ends a booking is covered by the sweep.
- **Keys:** `GOOGLE_MAPS_API_KEY` is the server key (meant to be locked to this server's IP); the admin pages' browser maps use `GOOGLE_MAPS_BROWSER_KEY` (falls back to the server key); the app's key (CI secret `MAPS_API_KEY`) only needs the Maps SDKs for Android/iOS. `users.app_version` / `app_platform` (from the app's `X-App-Version` / `X-App-Platform` on `GET /auth/me`; older apps show `<=1.1.4`) tell how many have updated before forcing an update.

### Flash (parcel) deliveries

A `Booking` row with `is_flash=True`. Same state machine, but requires `receiver_phone`, and `booking_ref` is prefixed `FL` instead of `ZG`. The admin panel splits them: `/admin/bookings` shows rides (where `is_flash=False`) and `/admin/flash` shows parcels.

### WebSocket events the backend emits

| Event                  | To       | Payload key fields                                            |
| ---------------------- | -------- | ------------------------------------------------------------- |
| `new_ride_request`     | driver   | full booking summary + customer name/phone + 30s expiry + `lady_driver_requested` |
| `booking_update`       | both     | `booking_id`, `status` (string)                               |
| `no_drivers_available` | customer | `booking_id`, `booking_ref` (+ `lady_driver`, `message` when no lady driver was found) |
| `passenger_location_update` | driver | `booking_id`, `lat`, `lng`, `at` — the customer's shared point while the driver is on the way |
| `passenger_location_stopped` | driver | `booking_id` — the customer switched sharing off |
| `customer_location_update` | admins on `/ws/admin/customers` | `booking_id`, `lat`, `lng`, `at`, `customer_id`, `status` (no name or phone) |
| `customer_location_stopped` | admins on `/ws/admin/customers` | `booking_id` |
| `route_changed` | both | `booking_id`, `version` — fetch `GET /bookings/{id}/route` again (no push notification) |
| `new_food_order` / `new_market_order` | restaurant / store owner | `food_order_id` or `market_order_id`, `order_ref`, `items_count`, `final_amount`, customer, address — rings the order bell |
| `merchant_order_reminder` | restaurant / store owner | `food_order_id` or `market_order_id`, `order_ref`, `minutes_waiting` (+ `minutes_left` for food) — once a minute while unanswered |

Customer dispatch: when a booking is created, **every** available online, approved driver within the search radius gets `new_ride_request` at once (`find_all_nearby_drivers`). Rides go only to the booked vehicle type, flash and courier parcels to any type, and a driver about to finish a nearby trip can get a ride as a back-to-back request. The first to accept (`POST /bookings/{id}/accept`) wins, and the others get `ride_taken`.

### Lady drivers and "female passengers only" (see [app/services/gender_service.py](ziggo_backend/app/services/gender_service.py))

- `users.gender` is `female`, `male` or empty; `users.gender_source` says who set it. Drivers: read from the NIC (Sri Lankan NIC day-of-year + 500 = female) by `apply_nic_gender` wherever a NIC is saved. Customers: chosen once in the app (`PATCH /customer/profile` with exactly `female`/`male`; older apps' `Female`/`Male`/`Other` are ignored because they don't warn that it locks). An admin's choice (driver edit form, Riders page) is never overridden.
- **Lady drivers across all vehicle types**: any driver registered as female (`users.gender == "female"`) is a lady driver regardless of vehicle type. A female customer can book a ride of any vehicle type with `lady_driver: true` (`bookings.lady_driver_requested`; estimates count `lady_drivers_nearby` per vehicle type). Any female driver can switch on `drivers.female_passengers_only`; read it through `gender_service.female_passengers_only(driver)`. Both apply to rides only (rentals and return trips included, not flash/courier parcels) and never change the price.
- **Every place that offers or hands a ride to a driver must apply the rule**: `matching_service.drivers_for_customer` / `gender_service.refusal_for_driver`. Today that is `create_booking`, `scheduled_dispatch.dispatch_booking`, the cancelled-ride notice to nearby drivers and accept (403). Scan-and-go is deliberately not filtered (the driver picks the passenger in person). A new dispatch path needs it too.
- No lady driver: the customer gets `no_drivers_available` with `lady_driver` + `message`, and `POST /bookings/{id}/any-driver` re-dispatches to everyone and restarts the search clock. Either way to any driver (that endpoint, or the app booking again with `include_bikes: true`) sets `bookings.include_bikes`: the Scooter ride is then also offered to Bike drivers, at the Scooter price. Dispatch sites pass `matching_service.dispatch_vehicles(booking)` to `find_all_nearby_drivers`, which takes a list of types.
- Staging checks: `deploy/staging/gender_checks.py`, `deploy/staging/lady_driver_checks.py`.

### Customer live location and the Customer Map (see [app/services/passenger_location_service.py](ziggo_backend/app/services/passenger_location_service.py))

- On a ride (not a parcel) waiting for pickup, the customer can switch on "Share my live location with driver". It is per booking and off by default. The app sends points only while it is in the foreground (`BookingProvider` sharing section: every 5 s when moved 10 m, a 20 s heartbeat) to `POST /bookings/{id}/passenger-location`; `DELETE` stops it. 400 for parcels, 409 once the trip has started.
- Only the latest point is kept, on the booking (`bookings.passenger_sharing`, `passenger_lat`/`_lng`, `passenger_location_at`); there is no trail. It goes to the accepting driver (`passenger_location_update`) and to the admin Customer Map channel. `BookingResponse.passenger_location` carries it only while fresh (`LIVE_SECONDS` = 60).
- **The point is wiped** when the trip starts or ends (`update_booking_status`), on a search timeout (poll and `auto_cancel`), on `DELETE`, and by the `auto_cancel` sweep (`forget_stale`, every 30 s) for anything no longer waiting or not updated for 10 minutes. A new path that ends a booking should call `passenger_location_service.clear` too; the sweep only catches it later.
- The driver app shows it as a green "Customer | updated N s ago" marker beside the pickup (`DriverProvider.passengerLocation`), hidden after 60 s.
- **Admin Customer Map** (`/admin/customer-map`, [customer_map_service.py](ziggo_backend/app/services/customer_map_service.py)), superadmin and admin only (data entry is refused, and so is its WebSocket). Active trips are drawn at the fresh shared point, else the pickup, or the driver once under way. Every other customer who has booked sits at the pickup of the latest booking, coloured by a 0-100 score of how recently the last ride (not parcel) was completed: 100 today, 0 at `SCORE_DAYS` (60) days or never. The feed has no phones; `POST /admin/customer-map/customers/{id}/phone` returns one and writes `admin_phone_reveals` (who, which customer, booking, when), which super admins see on the page.
- Staging checks: `deploy/staging/customer_location_checks.py`, `deploy/staging/customer_map_checks.py`.

### Restaurant and market new-order alerts (see [merchant_order_alerts.py](ziggo_backend/app/services/merchant_order_alerts.py))

- A new order rings the owner's phone with the **order bell** (`order_alert.mp3` / `.caf`, a counter-bell "ding-ding", not the driver's ride alarm) on its own Android channel `ziggo_merchant_orders_v1` (alarm stream, rings through silent mode). Backend: `fcm_service.MERCHANT_ORDER_EVENTS`; app: `merchantOrderEvents` in `fcm_service.dart`. Apps from before the channel existed fall back to the default channel and sound.
- While an order is unanswered the auto-cancel sweep sends `merchant_order_reminder` once a minute for 5 minutes. Food orders are auto-cancelled at 5 minutes (`auto_cancel.STALE_AFTER_SECONDS`) and the owner is told; market orders have no auto-cancel and just stop reminding.
- In the app, [MerchantOrderAlert](ziggo_app/lib/core/notifications/merchant_order_alert.dart) loops the bell while the merchant home screen is open and orders wait (up to 5 minutes each), and each new waiting order pops up in [incoming_order_sheet.dart](ziggo_app/lib/modules/common/widgets/incoming_order_sheet.dart) with Accept / Reject. In the background the pushes ring instead; opening the app clears them from the tray.
- Every push to an owner carries a per-order tag (`merchant_food_<id>` / `merchant_market_<id>`) so reminders and the cancel notice replace each other. Order updates sent to an owner set `audience: "merchant"` for owner wording and the normal sound.
- **Customers can't cancel food orders** (as on PickMe): `POST /food/orders/{id}/cancel` answers 403. Market orders can still be cancelled by the customer while pending.
- Accept / Reject lock the order row (`with_for_update`), as does the auto-cancel sweep, so they can't both win. A second Accept, or a Reject of a cancelled order, is a no-op; Accept on a cancelled order is a 409 naming the reason. Reject refunds wallet and redeemed points.
- Tests: `tests/test_merchant_order_alerts.py`.

**The customer's side** (`fcm_service._customer_order_text`): each order step (accepted, preparing, ready / finding a rider, rider on the way, on the way, completed, cancelled) is one plain notification with the normal sound on `ziggo_general_alerts_v2`, worded for the customer, tagged `order_food_<id>` / `order_market_<id>` so the next step replaces it. Payload hints: `self_pickup` and `delivery_mode` on ready, `rider_assigned` when a rider accepts. "No riders found" for a food or Mart order is sent to the customer without a push (`fcm=False`; the restaurant or store finds a rider), and a rider's own status change is not pushed back to them. Tests: `tests/test_customer_order_notifications.py`.

### Food order tracking (admin)

- **Pages** ([food_tracking.py](ziggo_admin_panel/food_tracking.py), its own router mounted in `main.py`): `/admin/food-orders` lists every order live (counts per step, orders late at a step flagged, filters) and `/admin/food-orders/{id}` shows one with a live map of the rider (`/ws/admin` `driver_location_update`), a timeline and the rider dispatch history. Per-order amounts for every admin; today's totals and missed orders per restaurant only for `can_see_business_totals`. Live Tracking shows every delivery on the road (see below).
- **Dispatch log** (`food_dispatch_logs`): `food._broadcast_to_riders` records each dispatch: the delivery driver offered the order, every other delivery driver near the restaurant with why they were passed over, or one `no_driver` row. Accept and decline update the driver's row. Pass `trigger=` (`ready`, `new_order`, `rebroadcast`, `admin`) from any new caller. Logging never stops a dispatch (savepoint, own session).
- `food_orders.rider_assigned_at`, `cancelled_at` and `cancelled_by` (`restaurant`, `rider`, `system`): a new path that assigns a rider or cancels a food order should set them.
- How food dispatch works today: only the **nearest** free online delivery driver (`driver_type == "delivery"`) within 10 km gets the offer, for 30 s. Declining or not answering does not pass it on; the restaurant owner can send it again (`/restaurant/orders/{id}/rebroadcast`), and so can an admin (`/admin/food-orders/{id}/send-to-rider`); both go through `food.resend_to_riders`. Restaurants without an owner account skip the restaurant step and go straight to riders.
- Tests: `tests/test_food_tracking.py`.

### Live Tracking (admin)

- `/admin/live-tracking` ([live_tracking.html](ziggo_admin_panel/templates/live_tracking.html)) draws every online driver with the top-view vehicle images and lists every job on the road. Positions come from `/ws/admin` (`driver_location_update`); `/admin/live-tracking/feed` is fetched every 15 s, soon after a booking event, and every 5 s while the WebSocket is down.
- [live_jobs.py](ziggo_admin_panel/live_jobs.py) `live_jobs` puts rides, courier, Flash, food and Mart into one shape (`phase`: `waiting`, `to_pickup`, `at_pickup`, `to_drop`; `attention`: why to look at it). Scheduled trips appear once they are dispatched, and food and Mart orders once they are ready for a rider. A new service is added there and in the page's `TYPES`.
- **Vehicles glide** for as long as the gap between two GPS points (2 to 14 s), along the stored road route when both points are on it. The driver app sends a point at most every 10 s and only after moving 10 m, so a parked driver sends nothing: an open app connection (`manager.connected_user_ids()`) is what tells parked from "no signal" (`NO_SIGNAL_MIN`). Every online vehicle is in full colour, with a green dot, or a red one when there is no signal; only offline ones are grey.
- **Vehicles that would cover each other** share a circle with their number (green online, grey inactive; `findGroups` in the page); a click zooms in on them. Vehicles on a job, the chosen one and, from city zoom on, moving ones are always drawn. The legend says how many drivers are on the map and how many have no location yet.
- **Road lines** come from `/admin/live-tracking/jobs/{kind}/{id}/route`: solid when the road is known, dashed and straight only when Google gives none (ETA is then an estimate at 25 km/h). Rides and parcels use the booking's stored route (`route_service.for_admin` works out a missing one, which the apps then reuse). Food and Mart routes are kept in `food_orders.delivery_route` / `market_orders.delivery_route` by [order_routes.py](ziggo_backend/app/services/order_routes.py): one Google call per leg, only while an admin has the map open, a new one when the rider is 60 m off the road (at most once a minute, 15 per leg), deleted by the auto-cancel sweep when the order is over. The Bookings page's `/admin/bookings/{id}/route` still never asks Google.
- **All Drivers** under the map lists every approved driver with search and All / Active / Inactive / Food filters; it is drawn only when scrolled to. "Inactive: On" puts offline drivers on the map at their last location.
- "Send to nearest rider" (`POST /admin/food-orders/{id}/send-to-rider`, `/admin/market-orders/{id}/send-to-rider`) offers the order again; the rider still has to accept. Ziggo has no way to move a trip to another driver.
- The admin login ends after `session_timeout_minutes` (30 by default) and is not renewed, so the page shows a warning instead of a frozen map. Tests: `tests/test_live_tracking.py`.

### Admin dashboard

- `/admin/dashboard` gets everything from [dashboard_summary.py](ziggo_admin_panel/dashboard_summary.py) `build_summary`. For every service (rides, rentals, Flash, courier, food, Mart, event tickets, Gold) it shows what is in progress now, today and the last 7 or 30 days. Days are Sri Lanka days, and an order counts on the day it finished. It also has a "Needs attention" list, people counts and a daily sales chart stacked by service.
- Needs attention covers open SOS alerts, stuck food orders, trips waiting for a driver, Mart orders waiting for the store, incidents from the last hour (what drivers see), support tickets, wallet top-ups, driver applications, unread website messages and restaurants without an owner.
- Commission per service uses the Finance rules (`finance_service._food_split`, `_market_split`, `Booking.platform_fee`, `EventOrder.convenience_fee`); Gold counts in full.
- Completed and cancelled counts, sales, commission, the chart and top-ups are shown only when `can_see_business_totals` allows. Data entry staff see what's running and the attention list.
- To add a service, add its row in `_services`, its series in `_chart` (`CHART_SERIES`, in the palette's fixed order) and any queue in `_attention`. Tests: `tests/test_dashboard_summary.py`.

### Database

- Production and staging run **Postgres 16** in Docker; the containers get `DATABASE_URL` from docker-compose. SQLite (`sqlite+aiosqlite:///./ziggo.db`) is only the bare local-dev fallback.
- Schema changes are applied when the backend starts, by `app/services/schema_sync.py` (`create_all` for new tables, `PENDING_COLUMNS` for new columns), not by Alembic. It cannot add values to Postgres enum types (`user_role`, `booking_status`, …), so avoid new enum values.
- `DATABASE_URL` is the async URL (used by the app). `SYNC_DATABASE_URL` is what alembic uses.
- Models live in [app/models/](ziggo_backend/app/models/) — split per domain (`user.py`, `booking.py`, `food.py`, `market.py`, `misc.py`) and re-exported from `__init__.py`.
- All `created_at`/`updated_at` use `server_default=func.now()`.

### Seed data ([seed.py](ziggo_backend/seed.py))

Idempotent — safe to re-run. Creates:
- 3 admins (`0700000000`–`0700000002`); seed.py resets their passwords to `admin123` on every run, so never run it against production
- 1 demo customer (`0771234567`, wallet Rs. 2450)
- 6 demo drivers across Colombo, all APPROVED + online, mixed `vehicle_type`
- 5 fare-setting rows (bike/tuk/car/van/truck)
- 3 promo codes: `ZIGGO50`, `FLAT100`, `WELCOME`
- 4 restaurants (with menu categories + items)
- 2 market vendors (with products)

In `DEV_MODE` you can use any 6-digit OTP returned by `/auth/send-otp` (the response includes `dev_otp`). The README mentions `123456` as the demo OTP — that only works if you actually requested it (it's just whatever the last OTP was).

---

## 4. Flutter app — quick reference

### Run

```powershell
cd ziggo_app
flutter pub get
flutter run
```

### Host detection ([lib/core/network/host_resolver.dart](ziggo_app/lib/core/network/host_resolver.dart))

- Release builds use `https://ziggo.lk`.
- A build made with `--dart-define=API_HOST=...` uses only that host, never falling back to production, and shows a STAGING (test.ziggo.lk) or DEV banner.
- Debug builds without `API_HOST` also probe `http://localhost:8030` and `http://10.0.2.2:8030`.

### State management

Plain `provider` (no riverpod/bloc). All providers are registered in [lib/main.dart](ziggo_app/lib/main.dart) `MultiProvider`:

`AuthProvider`, `BookingProvider`, `WalletProvider`, `FoodProvider`, `MarketProvider`, `NotificationsProvider`, `PromosProvider`, `AddressesProvider`, `DriverProvider`.

Pattern: each provider holds a `Map<String, dynamic>?` of the current entity (e.g. `activeBooking`), exposes async methods that hit `ApiClient.instance.dio`, sets `_lastError` on `DioException`, and calls `notifyListeners()`.

### Realtime

- `core/network/ws_client.dart` opens one connection per provider that needs it. Token is supplied at `connectRealtime(token)`. `BookingProvider` and `DriverProvider` both have their own `WsClient` instance.
- Events are dispatched by string matching `event` against `'new_ride_request'`, `'booking_update'`, `'ride_taken'`, etc.

### Map

- Maps use Google Maps (`google_maps_flutter`), wrapped by [`ZiggoMap`](ziggo_app/lib/core/map/ziggo_map.dart). The key comes from the build: `MAPS_API_KEY` in CI, `GOOGLE_MAPS_API_KEY` in the app's `.env`; it only displays maps (no key literal in source; a release build without one fails).
- Routes, addresses and place search go through the backend (`/api/v1/maps/*`, see "Google Maps for the apps" in §3) via [maps_service.dart](ziggo_app/lib/core/map/maps_service.dart); the app never calls Google web services. Signed out (guest) it gets nothing back and falls back to [places.dart](ziggo_app/lib/core/map/places.dart) landmarks, "Current location" and straight lines.
- Ride routes are one per booking leg from `GET /bookings/{id}/route`, kept in `BookingProvider.routes` / `DriverProvider.routes` ([trip_routes.dart](ziggo_app/lib/core/map/trip_routes.dart)) and shrunk on the phone with [route_progress.dart](ziggo_app/lib/core/map/route_progress.dart) (`RouteGeometry.remaining`, `nextTurn`). Never re-fetch a route as the driver moves; the server sends `route_changed` when it re-routes.
- Pin-drop screens look an address up only when the pin stops 15 m or more from the place it showed ([pin_address.dart](ziggo_app/lib/core/map/pin_address.dart)). Search screens pass one `MapsService.newSessionToken()` per search.
- Live location uses the OS GPS via `geolocator`.

### Theming — "soft-shadow" design language

Material 3, royal-blue brand seed in [app_colors.dart](ziggo_app/lib/app/app_colors.dart), Outfit font via `google_fonts`. The look is **minimal, rounded-everywhere, soft diffuse shadows** (Foodix-style):
- Radius/spacing/shadow tokens live in [app_styles.dart](ziggo_app/lib/app/app_styles.dart) `AppStyles` — `radiusXs..Xl` (12→36), `shadowSm/Md/Lg` are low-opacity large-blur. Use these tokens, don't hardcode.
- `AppStyles.card()` is **borderless + soft-shadowed by default**. `SoftCard` (in app_styles.dart) is the standard white rounded card widget — prefer it for new surfaces.
- `PrimaryButton`, `GradientServiceTile`, `GlassPill` (app_styles.dart) and `GlassCard` (core/widgets) are the shared building blocks.
- Theme defaults (radii, soft shadows, transparent appbar) are in [app_theme.dart](ziggo_app/lib/app/app_theme.dart) — themed `ElevatedButton`/`Card`/inputs inherit the look automatically. Match this in any new screen.

### Customer navigation shell

[customer_shell.dart](ziggo_app/lib/modules/customer/screens/customer_shell.dart) is a 5-tab `IndexedStack` with the floating [CurvedNavbar](ziggo_app/lib/core/widgets/curved_navbar.dart): `0 Mart · 1 Rides · 2 Home (raised center, default) · 3 Alerts · 4 Profile`. Tabs map to `MarketHomeScreen / FareEstimateScreen / HomeScreen / NotificationsScreen / ProfileScreen`. The shell uses `extendBody: true`, so screens need ~104px bottom padding to clear the navbar.

### Auth-aware routing

[lib/main.dart](ziggo_app/lib/main.dart) `_Root` is the gatekeeper:
1. Show `SplashScreen` for 3 s.
2. If `AuthProvider.status != authenticated` → `RoleSelectionScreen`.
3. Else, lazily connect booking WS + `loadActive()`, then route to `DriverHomeScreen` if `role == 'driver'` else `CustomerShell`.

---

## 5. Conventions to follow

- **Money** is always `DECIMAL(10,2)` on the backend, `Decimal` in Python, `double`/`float` in JSON. Always `Decimal(str(value))` when converting from float.
- **Coordinates** are `DECIMAL(10,7)` on the backend.
- **Datetimes** are timezone-aware UTC: `datetime.now(timezone.utc)`.
- **Booking refs** are `ZG` + 8-hex for rides, `FL` + 8-hex for flash deliveries (`secrets.token_hex(4).upper()`).
- **Currency** is LKR everywhere; UI shows `Rs.<int>`.
- **Phone numbers** are stored as the user typed them (`+94...` or `0...`). Seed data uses the `0...` form; the README documents both depending on context.
- **noqa: E712 / E711** is intentional throughout queries — `is_online == True` and `valid_to == None` are SQLAlchemy filter expressions, not Pythonic comparisons. Don't "fix" them to `is True` / `is None`.
- **Enums** are Python `str, enum.Enum` and stored via `SQLEnum(Cls, name="…")`. When comparing to a value from JSON, compare `enum.value` not the enum directly.
- **Errors from FastAPI** come back as `{"detail": "..."}`. Flutter consistently reads `e.response?.data?['detail']?.toString()`.
- **No comments** in code unless the *why* is non-obvious. The existing codebase has some explanatory comments — match that style for tricky bits, skip for trivial code.
- **No new top-level files / docs** unless the user asks for them.

---

## 6. Common task → starting points

| If the user asks…                                       | Start here                                                                 |
| ------------------------------------------------------- | -------------------------------------------------------------------------- |
| Add a backend endpoint                                  | New handler in the matching `app/api/v1/<domain>.py`; if it needs auth use `Depends(get_current_user)` or `require_role(...)`. Add a schema to `app/schemas/<domain>_schema.py`. |
| Add a new SQLAlchemy column / table                     | Edit the model under `app/models/`. New tables are created at startup; a new column on an existing table also needs an entry in `PENDING_COLUMNS` in `app/services/schema_sync.py` (nullable or with a default). |
| Wire a Flutter screen to a new endpoint                 | Pick (or create) a provider under `lib/modules/<area>/`. Use `ApiClient.instance.dio`. Match the error-handling pattern of existing providers. |
| Tweak fare math                                         | [services/fare_service.py](ziggo_backend/app/services/fare_service.py). Admin can also live-edit at `/admin/fare-settings`. Keep `tests/test_fare_golden.py` passing. |
| Change driver matching                                  | [services/matching_service.py](ziggo_backend/app/services/matching_service.py) — the in-memory scan is the only place. |
| Push a new realtime event                               | Add `await manager.send(user_id, "<event>", {...})` in the backend; handle in `BookingProvider` or `DriverProvider` `_onWsEvent`. |
| Modify the admin panel                                  | Add route in [ziggo_admin_panel/routes.py](ziggo_admin_panel/routes.py); template under `ziggo_admin_panel/templates/`. Pages all extend `base.html` and pass `active_page` for nav highlighting. |
| Real Twilio / Stripe                                    | The README lists the 5 files to touch. Don't refactor anything else when wiring real keys — the rest of the app is intentionally stub-friendly. |
| Driver document upload UI                               | `DriverDocument` model + endpoint exist; the Flutter screen is the missing piece (`modules/driver/screens/driver_registration_screen.dart` is the natural place). |

---

## 7. Things to watch out for

- **Forgetting `await db.commit()`**: every mutation handler ends with `await db.commit()` then often `await db.refresh(...)`. Skipping commit silently rolls back on session close.
- **WebSocket manager is in-process only**: a second uvicorn worker breaks broadcasts. The fix is documented in the README — swap `ws_manager.py` for Redis pub/sub. Don't add `--workers 2` to the dev command.
- **Decline forwarding hits the DB twice with nested executes** — see `decline_booking`'s `(await db.execute(select(Customer.user_id)...))` inside a `select(User)`. Works, but ugly. If you touch it, use two clean queries.
- **`Booking.is_flash` index split**: `/admin/bookings` filters `is_flash == False`, `/admin/flash` filters `is_flash == True`. Anything booking-listing-related on the admin side has to honor this split.
- **Schemas mismatch with model fields**: some response models (e.g. `FoodOrderResponse`) don't include `items` even though the model has them. Re-check the schema before assuming a field is round-tripped.
- **Places**: the backend stores lat/lng plus free-form address strings everywhere; the app's place search goes through the backend's `/api/v1/maps/autocomplete` (`core/map/maps_service.dart`) plus the static POIs in `core/map/places.dart`.
- **Tests**: the backend tests in `ziggo_backend/tests/` (fare golden, districts, launch locations, genders, customer location, Customer Map) run with `deploy/staging/run-backend-tests.sh`; `deploy/staging/*_checks.py` exercise staging end to end. `ziggo_app/test/` is still the default Flutter scaffold, so app changes are only compiled by the staging APK build; try them on a phone.

---

## 8. Test logins (staging only)

| Who | Login |
| --- | --- |
| Admin (web, test.ziggo.lk/admin) | `0700000000` (superadmin), `0700000001`, `0700000002`; passwords are in `/root/ziggo-staging-admin-logins.txt` on the server |
| Test customer | `0771234567`; the staging API returns the OTP and the app fills it in |
| Test drivers | `0771000001` … `0771000006` (tuk, bike, car, mini, van, moto scooter) |
| Restaurant / vendor owner | `0771100001` / `0771200001` |

These exist only on staging. Never use test logins or default passwords on the live site.
