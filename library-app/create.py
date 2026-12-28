from library.tables import TABLES, create_tables

from bidbms import BIDBMS

db = BIDBMS("../data")
create_tables(db)
for name in TABLES:
    db.table(name).copy_from_csv(f"{name}.csv")
