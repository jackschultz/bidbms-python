from datetime import date
from decimal import Decimal

from bidbms import BIDBMS, IntegrityError

db = BIDBMS("../data")
loans = db.table("loans")
reads = db.table("reads")
reviews = db.table("reviews")
users = db.table("users")

returned_loan = loans.where("id", "=", 9).update(returned_at=date(2026, 12, 5))
finished_morning = reads.where("id", "=", 4).update(
    finished_at=date(2026, 12, 6),
    status="finished",
    pages_read=666,
)
new_review = reviews.insert(
    user_id=1,
    book_id=4,
    rating=Decimal("4.85"),
    notes="Strong finish",
    reviewed_at=date(2026, 12, 6),
)
new_loan = loans.insert(
    copy_id=1,
    user_id=4,
    lent_at=date(2026, 12, 7),
    due_at=date(2027, 1, 6),
)

print(f"Returned loan #9: {returned_loan} loan")
print(f"Finished The Morning Star (read #4): {finished_morning} read")
print(f"Added review #{new_review['id']} (rating={new_review['rating']})")
print(f"Lent copy #1 to Mike (user_id=4): loan #{new_loan['id']}")

try:
    loans.insert(
        copy_id=99,
        user_id=4,
        lent_at=date(2026, 12, 8),
        due_at=date(2027, 1, 7),
    )
except IntegrityError as exc:
    print(f"Refused bad copy_id: {exc}")

try:
    users.where("id", "=", 2).delete()
except IntegrityError as exc:
    print(f"Refused deleting a person with loans: {exc}")
