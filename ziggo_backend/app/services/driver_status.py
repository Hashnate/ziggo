"""Whether a driver is a new applicant waiting for review, or suspended.

One rule for every admin page, export and count.

Suspending (staff) turns `is_approved` off and sets SUSPENDED; the commission
block sets SUSPENDED and leaves `is_approved` on. Settling commission used to
turn a staff-suspended driver's status back to APPROVED while `is_approved`
stayed off, so that pair means suspended too: nothing else writes it.
"""
from sqlalchemy import and_, or_

from ..models import Driver, DriverStatus


def waiting_review_clause():
    return or_(Driver.status == DriverStatus.PENDING, Driver.status.is_(None))


def suspended_clause():
    return or_(
        Driver.status == DriverStatus.SUSPENDED,
        and_(Driver.status == DriverStatus.APPROVED, Driver.is_approved.is_not(True)),
    )


def is_waiting_review(driver) -> bool:
    return driver.status in (None, DriverStatus.PENDING)


def is_suspended(driver) -> bool:
    return driver.status == DriverStatus.SUSPENDED or (
        driver.status == DriverStatus.APPROVED and not driver.is_approved
    )
