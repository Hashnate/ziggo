from pydantic import BaseModel, Field
from typing import Optional, List
from datetime import datetime

from ..models.booking import BookingStatus


class StopRequest(BaseModel):
    """An intermediate waypoint (BRD: CD-19)."""
    lat: float
    lng: float
    address: Optional[str] = None


class PackageRequest(BaseModel):
    """A package details entry for courier deliveries."""
    weight_kg: float
    type: Optional[str] = "Parcel"


class FareEstimateRequest(BaseModel):
    service_type: str
    pickup_lat: float
    pickup_lng: float
    drop_lat: float
    drop_lng: float
    promo_code: Optional[str] = None
    trip_type: str = "one_way"  # one_way | return
    is_flash: bool = False
    parcel_weight_kg: Optional[float] = None
    # Courier (island-wide, weight-priced) parcel delivery.
    is_courier: bool = False
    # Rental fields — when is_rental=True we ignore drop_* and price by
    # hourly_rate * rental_hours.
    is_rental: bool = False
    rental_hours: Optional[int] = Field(default=None, ge=1, le=24)
    # BRD: RW-02 — optional preview of points redemption on the estimate
    redeem_points: int = 0
    # BRD: CD-19 — up to N intermediate stops (server clamps to admin limit)
    stops: List[StopRequest] = Field(default_factory=list)
    packages: List[PackageRequest] = Field(default_factory=list)
    # Phase 2, feature 03 — the reply then says how many lady drivers are nearby.
    lady_driver: bool = False


class BulkFareEstimateRequest(BaseModel):
    service_types: List[str]
    pickup_lat: float
    pickup_lng: float
    drop_lat: float
    drop_lng: float
    promo_code: Optional[str] = None
    trip_type: str = "one_way"
    is_flash: bool = False
    parcel_weight_kg: Optional[float] = None
    is_courier: bool = False
    is_rental: bool = False
    rental_hours: Optional[int] = Field(default=None, ge=1, le=24)
    redeem_points: int = 0
    stops: List[StopRequest] = Field(default_factory=list)
    packages: List[PackageRequest] = Field(default_factory=list)
    lady_driver: bool = False


class FareEstimateResponse(BaseModel):
    service_type: str
    distance_km: float
    duration_min: int
    fare_amount: float
    discount_amount: float
    final_amount: float
    original_amount: Optional[float] = None
    platform_fee: float
    driver_earnings: float
    promo_code: Optional[str] = None
    # Why a promo code that was sent isn't applied (shown to the customer as is).
    promo_message: Optional[str] = None
    surge_multiplier: float
    flash_surcharge: float = 0
    # Courier SLA (days) — only populated on courier estimates.
    courier_eta_days: Optional[int] = None
    # BRD: RS-07 — show this on the vehicle selection card
    points_earnable: int = 0
    # BRD: RW-02 — populated when the customer pre-applies points on estimate
    redeem_points_used: int = 0
    redeem_discount: float = 0
    redeem_reason: Optional[str] = None
    # BRD: CD-19 — multi-stop snapshot
    stop_count: int = 0
    stops_fee: float = 0
    # Custom Calculations / Deductions
    pickup_fee: float = 0
    boost: float = 0
    passenger_deductible: float = 0
    app_usage_charges: float = 0
    deductions: float = 0
    # "road" or "straight" (Google failed), set only while road distance is switched on
    distance_source: Optional[str] = None
    # Phase 2, feature 04 — set only when a district base fare or per-km rate was used
    district: Optional[str] = None
    district_base_fare: Optional[float] = None
    district_per_km_rate: Optional[float] = None
    # Phase 2, feature 02 — set only for a commission-free launch location
    commission_free: Optional[str] = None
    launch_location_id: Optional[int] = None
    commission_waived: Optional[float] = None
    # Phase 2, feature 03 — only when the estimate asked for a lady driver
    lady_drivers_nearby: Optional[int] = None
    # Geographic Custom Fare Zone fields
    custom_fare_zone_id: Optional[int] = None
    custom_fare_zone_name: Optional[str] = None
    zone_inside_km: Optional[float] = None
    zone_outside_km: Optional[float] = None
    zone_per_km_rate: Optional[float] = None
    regular_per_km_rate: Optional[float] = None


class BookingCreate(BaseModel):
    service_type: str
    pickup_lat: float
    pickup_lng: float
    pickup_address: str
    drop_lat: float
    drop_lng: float
    drop_address: str
    payment_method: str = "cash"
    promo_code: Optional[str] = None
    trip_type: str = "one_way"  # one_way | return
    # Flash parcel fields (only set when this is a parcel delivery, not a ride)
    is_flash: bool = False
    parcel_type: Optional[str] = None
    parcel_weight_kg: Optional[float] = None
    receiver_name: Optional[str] = None
    receiver_phone: Optional[str] = None
    friend_name: Optional[str] = None
    friend_phone: Optional[str] = None
    parcel_instructions: Optional[str] = None
    # Courier (island-wide, weight-priced) parcel delivery.
    is_courier: bool = False
    # Rental fields — when is_rental=True the customer is hiring the vehicle
    # for rental_hours. drop_* can be the same as pickup_* (no fixed dropoff).
    is_rental: bool = False
    rental_hours: Optional[int] = Field(default=None, ge=1, le=24)
    # BRD: RW-02 — points the customer wants to redeem at checkout
    redeem_points: int = 0
    packages: List[PackageRequest] = Field(default_factory=list)
    # BRD: CD-19 — up to N intermediate stops (server clamps to admin limit)
    stops: List[StopRequest] = Field(default_factory=list)
    scheduled_time: Optional[datetime] = None
    # Phase 2, feature 03 — female customers, rides only
    lady_driver: bool = False
    # No lady driver: book this Scooter ride with any Scooter or Bike driver
    include_bikes: bool = False


class DriverMini(BaseModel):
    id: int
    full_name: Optional[str] = None
    rating: Optional[float] = None
    vehicle_type: Optional[str] = None
    vehicle_number: Optional[str] = None
    vehicle_model: Optional[str] = None
    phone_number: Optional[str] = None
    vehicle_color: Optional[str] = None
    current_lat: Optional[float] = None
    current_lng: Optional[float] = None
    current_heading: Optional[float] = None
    profile_photo: Optional[str] = None
    vehicle_photo_url: Optional[str] = None
    completed_trips: Optional[int] = None

    class Config:
        from_attributes = True


class BookingResponse(BaseModel):
    id: int
    booking_ref: str
    status: BookingStatus
    service_type: str
    trip_type: str = "one_way"

    pickup_lat: float
    pickup_lng: float
    pickup_address: str
    drop_lat: float
    drop_lng: float
    drop_address: str

    requested_drop_lat: Optional[float] = None
    requested_drop_lng: Optional[float] = None
    requested_drop_address: Optional[str] = None

    distance_km: Optional[float] = None
    duration_min: Optional[int] = None
    fare_amount: Optional[float] = None
    discount_amount: Optional[float] = None
    final_amount: Optional[float] = None

    payment_method: Optional[str] = None
    payment_status: Optional[str] = None
    promo_code: Optional[str] = None

    booked_at: Optional[datetime] = None
    accepted_at: Optional[datetime] = None
    arrived_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    cancelled_at: Optional[datetime] = None
    cancellation_reason: Optional[str] = None
    cancelled_by: Optional[str] = None
    scheduled_at: Optional[datetime] = None


    customer_rating: Optional[int] = None
    customer_feedback: Optional[str] = None
    driver_rating: Optional[int] = None
    driver_feedback: Optional[str] = None
    driver: Optional[DriverMini] = None
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    otp: Optional[str] = None

    # Flash parcel fields (only present when is_flash=True)
    is_flash: bool = False
    parcel_type: Optional[str] = None
    parcel_weight_kg: Optional[float] = None
    receiver_name: Optional[str] = None
    receiver_phone: Optional[str] = None
    parcel_instructions: Optional[str] = None

    # Courier fields (only present when is_courier=True)
    is_courier: bool = False
    courier_eta_days: Optional[int] = None

    # Rental fields (only present when is_rental=True)
    is_rental: bool = False
    rental_hours: Optional[int] = None

    # Custom Calculations / Deductions
    pickup_fee: Optional[float] = 0
    boost: Optional[float] = 0
    passenger_deductible: Optional[float] = 0
    app_usage_charges: Optional[float] = 0
    deductions: Optional[float] = 0
    driver_earnings: Optional[float] = 0
    waiting_charge: Optional[float] = 0
    stops: List[dict] = Field(default_factory=list)

    # Food/Market specific fields
    is_food: bool = False
    is_market: bool = False
    items_price: Optional[float] = None
    restaurant_name: Optional[str] = None
    vendor_name: Optional[str] = None

    # Back-to-back indicator
    is_driver_completing_prior_trip: bool = False
    lady_driver_requested: bool = False
    include_bikes: bool = False
    # Customer live location while waiting for pickup: {lat, lng, at}, only while fresh.
    passenger_sharing: bool = False
    passenger_location: Optional[dict] = None
    # Goes up when the road route changes; the apps fetch GET /bookings/{id}/route again.
    route_version: Optional[int] = None

    class Config:
        from_attributes = True


class PassengerLocationUpdate(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)



class BookingStatusUpdate(BaseModel):
    status: BookingStatus
    reason: Optional[str] = None
    otp: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None


class BookingRateRequest(BaseModel):
    rating: int = Field(ge=1, le=5)
    feedback: Optional[str] = None


class BookingUpdateDestinationRequest(BaseModel):
    drop_lat: float
    drop_lng: float
    drop_address: str
    stops: List[StopRequest] = Field(default_factory=list)
