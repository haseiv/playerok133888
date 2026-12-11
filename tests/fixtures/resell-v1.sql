CREATE TABLE IF NOT EXISTS rm_settings (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rm_balance (
    platform TEXT PRIMARY KEY, amount INTEGER NOT NULL CHECK(amount >= 0), observed INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rm_offer (
    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, data TEXT NOT NULL, observed INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rm_purchase (
    id INTEGER PRIMARY KEY, offer_id TEXT NOT NULL REFERENCES rm_offer(id),
    fingerprint TEXT NOT NULL, snapshot TEXT NOT NULL,
    estimate INTEGER NOT NULL, approved INTEGER, actual INTEGER,
    state TEXT NOT NULL CHECK(state IN ('queued','approved','purchased','cancelled')),
    approved_at INTEGER, reference TEXT UNIQUE, receipt BLOB, purchased_at INTEGER,
    created INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS rm_unique_purchase
ON rm_purchase(fingerprint) WHERE state <> 'cancelled';
CREATE UNIQUE INDEX IF NOT EXISTS rm_unique_source
ON rm_purchase(offer_id) WHERE state <> 'cancelled';
CREATE TABLE IF NOT EXISTS rm_stock (
    sku TEXT PRIMARY KEY, purchase INTEGER NOT NULL UNIQUE REFERENCES rm_purchase(id),
    cost INTEGER NOT NULL, price INTEGER NOT NULL, license_type TEXT NOT NULL,
    payload BLOB NOT NULL, payload_kind TEXT NOT NULL, filename TEXT, hash TEXT NOT NULL UNIQUE,
    created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rm_image (
    sku TEXT NOT NULL REFERENCES rm_stock(sku), slot INTEGER NOT NULL CHECK(slot BETWEEN 1 AND 10),
    content BLOB NOT NULL, hash TEXT NOT NULL, PRIMARY KEY(sku,slot), UNIQUE(sku,hash)
);
CREATE TABLE IF NOT EXISTS rm_listing (
    sku TEXT PRIMARY KEY REFERENCES rm_stock(sku), card TEXT NOT NULL,
    queued INTEGER NOT NULL DEFAULT 0, lot_id TEXT UNIQUE,
    delivery TEXT NOT NULL DEFAULT 'manual' CHECK(delivery IN ('manual','native')),
    published_price INTEGER, active INTEGER NOT NULL DEFAULT 0 CHECK(active IN (0,1))
);
CREATE TABLE IF NOT EXISTS rm_order (
    id TEXT PRIMARY KEY, sku TEXT NOT NULL REFERENCES rm_stock(sku), lot_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','delivered','blocked','refunded')),
    gross INTEGER, fee INTEGER, extra INTEGER, cost INTEGER NOT NULL,
    created INTEGER NOT NULL, delivered INTEGER, refunded INTEGER,
    refund INTEGER, refund_fee INTEGER, note TEXT
);
CREATE TABLE IF NOT EXISTS rm_allocation (
    sku TEXT PRIMARY KEY REFERENCES rm_stock(sku), order_id TEXT NOT NULL UNIQUE REFERENCES rm_order(id)
);
CREATE TABLE IF NOT EXISTS rm_price (
    id INTEGER PRIMARY KEY, sku TEXT NOT NULL REFERENCES rm_stock(sku),
    old INTEGER, new INTEGER NOT NULL, created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rm_ai_cache (key TEXT PRIMARY KEY, card TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rm_ai_charge (
    id INTEGER PRIMARY KEY, cost INTEGER NOT NULL, reserved INTEGER NOT NULL,
    created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rm_log (
    id INTEGER PRIMARY KEY, event TEXT NOT NULL, subject TEXT NOT NULL, created INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS rm_order_delivered ON rm_order(delivered);
