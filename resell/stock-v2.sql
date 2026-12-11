CREATE TABLE rm_stock (
    sku TEXT PRIMARY KEY, source TEXT NOT NULL CHECK(json_valid(source)),
    cost INTEGER NOT NULL CHECK(cost >= 0), price INTEGER NOT NULL CHECK(price >= 0),
    license_type TEXT NOT NULL CHECK(license_type IN ('single','repeatable')),
    payload BLOB NOT NULL, payload_kind TEXT NOT NULL CHECK(payload_kind IN ('text','file')),
    filename TEXT, hash TEXT NOT NULL UNIQUE, created INTEGER NOT NULL
);
